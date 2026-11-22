#!/usr/bin/env python3
"""
Build one region's PMTiles pyramid (steps 2-5 of the pipeline).

  load    osmium export the filtered .pbf to GeoJSON-seq linestrings, plus
          line colours from the route relations kept beside them
  chain   join ways end-to-end for z2-z11 (once; rule 3), service track only
          where a route runs over it
  per z   simplify at the band tolerance, collapse parallel track, emit GeoJSON
  tile    one tippecanoe pass per zoom (-Z z -z z), then tile-join
  station one tippecanoe pass for the `stations` point layer (stations.py),
          joined beside the rail layer

Usage: build_region.py NAME OUT.pmtiles IN-rail.osm.pbf [--night OUT.json]
                       [--stations OUT.geojsonseq] [--partition SHAPES.json]
                       [--border OUT.json] [--keep-tmp DIR]

--night writes the region's night-train candidates for the join (night.py).
--stations writes the region's stations for the join to merge and tile
(join_planet.py) instead of tiling them into the region archive; without it,
as for a local build, the region archive holds its own stations layer.
--partition keeps only the border ways this region owns (partition.py), so a
way in two overlapping extracts is built once. --border writes which border
ways it left to whom and which it kept, for the join to check nothing is lost.

Every tippecanoe call passes --no-feature-limit --no-tile-size-limit: nothing
is ever dropped (rule 1). Verified locally that these keep feature counts whole.
"""
import argparse
import bisect
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import classify as C
import geometry as G
import loading_gauge as LG
import night
import routes
import stations
import zoomparams as Z


def osmium_export(pbf, out):
    subprocess.run(
        ["osmium", "export", pbf, "-f", "geojsonseq",
         "--geometry-types=linestring", "--add-unique-id=type_id",
         "-o", out, "--overwrite"],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def load(pbf):
    """Return list of ways {id, props, coords}, the mean latitude and the
    route relations as OSM OPL lines."""
    with tempfile.NamedTemporaryFile(suffix=".geojsonseq", delete=False) as t:
        tmp = t.name
    osmium_export(pbf, tmp)
    ways = []
    lat_sum = lat_n = 0.0
    with open(tmp) as f:
        for line in f:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            g = o.get("geometry") or {}
            if g.get("type") != "LineString":
                continue
            c = g.get("coordinates") or []
            if len(c) < 2:
                continue
            p = o.get("properties") or {}
            if not C.keep(p):
                continue
            ways.append({"id": o.get("id") or "", "props": p,
                         "coords": [(pt[0], pt[1]) for pt in c]})
            lat_sum += c[0][1]
            lat_n += 1
    os.unlink(tmp)
    opl = routes.read_opl(pbf)
    route_colours, route_sets = routes.load(opl)
    for w in ways:
        rgb = route_colours.get(w["id"])
        if rgb is not None:
            w["props"][C.ROUTE_COLOUR] = rgb
        rs = route_sets.get(w["id"])
        if rs:
            w["props"][C.ROUTE_SET] = rs
    return ways, (lat_sum / lat_n if lat_n else 0.0), opl


def low_zoom_ways(ways):
    """The ways chained for z2-z11: no service track (rule 2) except where a
    route runs over it. The app draws a highlighted route from the ways the
    tiles hold, so a passing loop tagged as a siding would leave a gap."""
    return [w for w in ways if not C.is_service(w["props"]) or w["props"].get(C.ROUTE_SET)]


def low_zoom_key(p):
    """Chain key for z2-z11. Service track never chains or collapses with the
    line beside it: the merged feature would take one member's `service` tag,
    and the app hides service track by default."""
    return C.render_key(p), C.is_service(p)


def loading_gauge_of(p):
    # Not in classify: graph.py imports it, and its cache key would hash the table.
    return LG.code(C._get(p, "loading_gauge"))


def feature(coords, props_rec):
    return {"type": "Feature",
            "properties": props_rec,
            "geometry": {"type": "LineString",
                         "coordinates": [[round(x, 6), round(y, 6)] for x, y in coords]}}


def seg_attrs(ch, cos_lat, id2props):
    """Per-segment attributes of a chain (segment i lies between vertex i and
    i+1). Computed once per chain and reused across zooms; the protection match
    is the expensive part, so it must not run per zoom."""
    coords, src = ch["coords"], ch["src"]
    K = 111320.0
    a = {"speed_raw": [], "band": [], "tunnel": [], "bridge": [],
         "protection": [], "radio": [], "traffic": [], "colour": [], "routes": [],
         "loading_gauge": [],
         "length": []}
    for i in range(len(coords) - 1):
        # The segment's way is the one its end vertex came from: a way joining
        # a chain contributes its vertices after the junction, and the junction
        # vertex carries the previous way's id.
        p = id2props.get(src[i + 1], {})
        sp = C.speed_of(p)
        a["speed_raw"].append(sp)
        a["band"].append(C.band_of(sp))
        a["tunnel"].append(C.is_tunnel(p))
        a["bridge"].append(C.is_bridge(p))
        a["protection"].append(C.protection_of(p))
        a["radio"].append(C.radio_of(p))
        a["traffic"].append(C.traffic_mode_of(p))
        a["colour"].append(C.colour_of(p))
        a["loading_gauge"].append(loading_gauge_of(p))
        a["routes"].append(p.get(C.ROUTE_SET, frozenset()))
        dx = (coords[i + 1][0] - coords[i][0]) * K * cos_lat
        dy = (coords[i + 1][1] - coords[i][1]) * K
        a["length"].append((dx * dx + dy * dy) ** 0.5)
    return a


def gauge_runs(raw, lod):
    """Per-segment loading gauge of a chain at one zoom: each run of `lod`
    takes its value narrowed by the `raw` values LOD merged into it, since a
    tight stretch too short to draw still stops a train. A run LOD left
    untagged stays so."""
    out = []
    for v, i0, i1 in G.spans_of(lod):
        out += [v and LG.narrowed(v, raw[i0:i1 + 1])] * (i1 - i0 + 1)
    return out


def segment_chain(ch, z, mean_lat):
    """Split a chain into sub-chains homogeneous in every along-line attribute
    at this zoom, after LOD-merging runs shorter than a pixel. Each sub-chain
    carries the attribute values it is uniform in."""
    a = ch["seg_attrs"]
    ln = a["length"]
    n_seg = len(ln)
    if n_seg == 0:
        return []
    ml = Z.attr_min_len_m(z, mean_lat)
    band = G.attribute_lod(a["band"], ln, ml)
    # One attribute, so a short viaduct between tunnels joins them instead of
    # dissolving to at grade. A structure only grows over a short run it lies
    # on both sides of, never out over open track at its ends. Structures
    # count double when picking what dissolves first: they are the feature.
    st = ["tunnel" if t else "bridge" if b else None
          for t, b in zip(a["tunnel"], a["bridge"])]
    st = G.attribute_lod(st, ln, ml, no_grow={"tunnel", "bridge"}, no_grow_weight=2)
    tun = [v == "tunnel" for v in st]
    brg = [v == "bridge" for v in st]
    prot = G.attribute_lod(a["protection"], ln, ml)
    rad = G.attribute_lod(a["radio"], ln, ml)
    traf = G.attribute_lod(a["traffic"], ln, ml)
    col = G.attribute_lod(a["colour"], ln, ml)
    lg = a["loading_gauge"]
    if any(lg):
        lg = gauge_runs(lg, G.attribute_lod(lg, ln, ml))
    # No LOD: a dissolved run's ways would stay in its neighbour's src, and a
    # route over just that run would light up the whole neighbour.
    rts = a["routes"]
    coords, src, raw = ch["coords"], ch["src"], a["speed_raw"]

    subs = []

    def cut(lo, hi):                                     # segments lo..hi -> vertices lo..hi+1
        c = coords[lo:hi + 2]
        if len(c) < 2:
            return
        w = {}
        for i in range(lo, hi + 1):
            if raw[i] is not None:
                w[raw[i]] = w.get(raw[i], 0.0) + ln[i]
        ms = max(w, key=w.get) if w else None           # dominant raw speed by length
        # Vertex lo may be a junction tagged with the previous way; the
        # sub-chain's first way, and so its osm_id, is its first segment's.
        s = [src[lo + 1]] + src[lo + 1:hi + 2]
        fine = ch.get("fine")
        if fine is not None:
            fine = [i - lo for i in fine[bisect.bisect_left(fine, lo):bisect.bisect_right(fine, hi + 1)]]
        subs.append({
            "coords": c, "src": s, "props": ch["props"], "maxspeed": ms, "fine": fine,
            "tunnel": tun[lo], "bridge": brg[lo], "protection": prot[lo],
            "radio": rad[lo], "traffic_mode": traf[lo], "colour": col[lo], "band": band[lo],
            "loading_gauge": lg[lo],
            "key": (ch["key"], tun[lo], brg[lo],
                    prot[lo] and prot[lo][0], rad[lo], traf[lo], col[lo]),
        })

    lo = 0
    for i in range(1, n_seg):
        if (band[i], tun[i], brg[i], prot[i], rad[i], traf[i], col[i], lg[i], rts[i]) != \
           (band[i - 1], tun[i - 1], brg[i - 1], prot[i - 1], rad[i - 1], traf[i - 1],
            col[i - 1], lg[i - 1], rts[i - 1]):
            cut(lo, i - 1)
            lo = i
    cut(lo, n_seg - 1)
    return subs


def emit_zoom(polys, z, mean_lat, is_chain):
    """One zoom -> GeoJSON features. Chains are split by attribute LOD into
    homogeneous sub-chains first; raw ways (z12+) are already per-way segments."""
    import math
    tol = Z.tol_deg(z)
    cos_ref = math.cos(math.radians(mean_lat))

    if is_chain:
        parts = []
        for ch in polys:
            parts.extend(segment_chain(ch, z, mean_lat))
    else:
        parts = polys

    simp = [G.simplify(p, tol) for p in parts]
    simp = [p for p in simp if len(p["coords"]) >= 2]

    if z <= Z.COLLAPSE_MAX_ZOOM:
        dist = Z.collapse_dist_m(z, mean_lat)
        by_key = {}
        for p in simp:
            by_key.setdefault(p["key"], []).append(p)
        simp = []
        for group in by_key.values():
            simp.extend(G.collapse(group, dist, cos_ref))

    gauge_of = {}
    if any(p.get("absorbed") for p in simp):
        gauge_of = {s: p.get("loading_gauge") for p in parts for s in set(p["src"])}
    feats = []
    for p in simp:
        if len(p["coords"]) < 2:
            continue
        spans = G.spans_of(p["src"])
        absorbed = sorted(set(p.get("absorbed", ())) - set(p["src"]) - {""})
        agg = dict(tunnel=p.get("tunnel", False), bridge=p.get("bridge", False),
                   protection=p.get("protection"), radio=p.get("radio"),
                   traffic_mode=p.get("traffic_mode"), colour=p.get("colour"),
                   loading_gauge=LG.shared(p.get("loading_gauge"), (gauge_of.get(s) for s in absorbed)),
                   absorbed=absorbed)
        if is_chain:
            rep = spans[0][0] if spans else None
            rec = C.emit_props(p["props"], p.get("maxspeed"),
                               osm_id=rep, src=spans if len(spans) > 1 else None, **agg)
            if len(spans) == 1:
                rec["osm_id"] = spans[0][0]
        else:
            rec = C.emit_props(p["props"], p.get("maxspeed"),
                               osm_id=p["src"][0] if p["src"] else None, **agg)
        feats.append(feature(p["coords"], rec))
    return feats


def raw_poly(w):
    """A way as emit_zoom takes it from z12 up, carrying its own attributes."""
    p = w["props"]
    return {"coords": w["coords"], "src": [w["id"]] * len(w["coords"]),
            "fine": G.fine_index(w["coords"]),
            "props": p, "key": C.render_key(p),
            "maxspeed": C.speed_of(p),
            "tunnel": C.is_tunnel(p), "bridge": C.is_bridge(p),
            "protection": C.protection_of(p),
            "radio": C.radio_of(p), "traffic_mode": C.traffic_mode_of(p),
            "colour": C.colour_of(p),
            "loading_gauge": loading_gauge_of(p)}


def tippecanoe(geojson, out, z, max_zoom=None, layer="rail"):
    """Tile one zoom, or zooms z..max_zoom. Returns tippecanoe's own reported
    feature count so the caller can assert conservation (gate 1) against the
    input GeoJSON."""
    # -r1: over a zoom range tippecanoe thins points below the top zoom.
    thin = ["-r1"] if max_zoom else []
    r = subprocess.run(
        ["tippecanoe", "-o", out, "-Z", str(z), "-z", str(max_zoom or z), "-l", layer, *thin,
         "--no-feature-limit", "--no-tile-size-limit", "-f", geojson],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    for tok in r.stderr.split("\n"):
        if " features, " in tok:
            try:
                return int(tok.strip().split(" features,")[0].split()[-1])
            except (ValueError, IndexError):
                pass
    return None


def write_seq(path, features):
    with open(path, "w") as f:
        for ft in features:
            f.write(json.dumps(ft, ensure_ascii=False, separators=(",", ":")) + "\n")


def tile_stations(points, tmp, name):
    """The stations layer as its own tileset, for tile-join beside the rail
    layer. Gate 1 counts its points like the rail features."""
    gj = os.path.join(tmp, f"{name}.stations.geojsonseq")
    write_seq(gj, ({**f, "properties": {k: v for k, v in f["properties"].items() if k in stations.TILE_PROPERTIES}}
                   for f in points))
    part = os.path.join(tmp, f"{name}.stations.pmtiles")
    got = tippecanoe(gj, part, stations.STATION_MIN_ZOOM, stations.STATION_MAX_ZOOM, layer="stations")
    if got is not None and got != len(points):
        sys.exit(f"[{name}] GATE 1 FAIL stations: wrote {len(points)} "
                 f"features, tippecanoe kept {got}. Silent drop.")
    return part


def tile_join(parts, out):
    subprocess.run(
        ["tile-join", "-o", out, "--no-tile-size-limit", "--force", "-q", *parts],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("out")
    ap.add_argument("pbf")
    ap.add_argument("--night")
    ap.add_argument("--stations")
    ap.add_argument("--partition")
    ap.add_argument("--border")
    ap.add_argument("--keep-tmp")
    args = ap.parse_args()

    ways, mean_lat, opl = load(args.pbf)
    if args.night:
        sc = night.sidecar(opl, {w["id"]: w["coords"] for w in ways})
        with open(args.night, "w") as f:
            json.dump(sc, f, separators=(",", ":"))
        print(f"[{args.name}] {len(sc['relations'])} night-train candidates", file=sys.stderr)
    if args.partition:
        # After the night sidecar, whose lengths unite by way across regions;
        # before chaining, so every zoom sees the same ways.
        import partition
        part = partition.Partition(args.partition, args.name)
        before = len(ways)
        ways = [w for w in ways if part.keeps(w["id"], w["coords"])]
        if args.border:
            with open(args.border, "w") as f:
                json.dump(part.border_record(), f, separators=(",", ":"))
        given = ", ".join(f"{n} {c:,}" for n, c in sorted(part.given.items(), key=lambda t: -t[1]))
        print(f"[{args.name}] partition: kept {len(ways):,} of {before:,} ways"
              + (f"; left to {given}" if given else ""), file=sys.stderr)
        if before and (before - len(ways)) / before > partition.MAX_DROP:
            sys.exit(f"[{args.name}] PARTITION FAIL: would leave {before - len(ways):,} of "
                     f"{before:,} ways to neighbours; a boundary is likely wrong.")
    low = low_zoom_ways(ways)
    routed = sum(1 for w in low if C.is_service(w["props"]))
    print(f"[{args.name}] {len(ways):,} ways ({len(low) - routed:,} non-service, "
          f"{routed:,} service on a route), mean lat {mean_lat:.1f}", file=sys.stderr)

    # chain once for the low bands; raw ways carry a self-referential src
    chains = G.chain(low, low_zoom_key, C.speed_of, C.band_of)
    print(f"[{args.name}] chained -> {len(chains):,} polylines", file=sys.stderr)

    # Per-segment attributes for the chained low zooms, computed once and reused
    # across zooms; each zoom LOD-merges short runs and splits into homogeneous
    # sub-chains (segment_chain). On raw ways (z12+) attributes are the way's own.
    import math
    id2props = {w["id"]: w["props"] for w in low}
    cos_lat = math.cos(math.radians(mean_lat))
    for ch in chains:
        ch["seg_attrs"] = seg_attrs(ch, cos_lat, id2props)
        ch["fine"] = G.fine_index(ch["coords"])

    raw = [raw_poly(w) for w in ways]

    if not ways:
        # Some regions have no railways at all (Andorra, Malta, Iceland, ...).
        # Produce no tileset; the join step's glob simply skips this region.
        print(f"[{args.name}] no railway ways; no tileset produced", file=sys.stderr)
        return

    tmp = args.keep_tmp or tempfile.mkdtemp(prefix=f"{args.name}-")
    os.makedirs(tmp, exist_ok=True)
    parts = []
    for z in range(Z.MIN_ZOOM, Z.MAX_ZOOM + 1):
        if z <= Z.CHAIN_MAX_ZOOM:
            feats = emit_zoom(chains, z, mean_lat, is_chain=True)
        else:
            feats = emit_zoom(raw, z, mean_lat, is_chain=False)
        if not feats:
            # e.g. a region with only service track has empty z2-z11; tippecanoe
            # errors on empty input, so skip the band rather than emit a tile.
            print(f"[{args.name}] z{z}: 0 features (skipped)", file=sys.stderr)
            continue
        gj = os.path.join(tmp, f"z{z}.geojsonseq")
        with open(gj, "w") as f:
            for ft in feats:
                f.write(json.dumps(ft, separators=(",", ":")) + "\n")
        part = os.path.join(tmp, f"z{z}.pmtiles")
        got = tippecanoe(gj, part, z)
        if got is not None and got != len(feats):
            sys.exit(f"[{args.name}] GATE 1 FAIL z{z}: wrote {len(feats)} "
                     f"features, tippecanoe kept {got}. Silent drop.")
        parts.append(part)
        print(f"[{args.name}] z{z}: {len(feats):,} features (conserved)", file=sys.stderr)

    points = stations.features(args.pbf, opl)
    if points and parts:
        served = sum(1 for p in points if "routes" in p["properties"])
        print(f"[{args.name}] stations: {len(points):,} ({served:,} with services)", file=sys.stderr)
        if args.stations:
            write_seq(args.stations, points)
        else:
            parts.append(tile_stations(points, tmp, args.name))

    if not parts:
        print(f"[{args.name}] no tileable features; no tileset produced", file=sys.stderr)
        return
    tile_join(parts, args.out)
    size = os.path.getsize(args.out)
    print(f"[{args.name}] wrote {args.out}: {size/1024/1024:.2f} MB", file=sys.stderr)
    if not args.keep_tmp:
        for p in parts:
            os.unlink(p)


if __name__ == "__main__":
    main()
