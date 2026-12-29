// Thin C-ABI wrapper over upstream AngusJohnson/Clipper2 (Clipper2_2.0.1)
// operating exclusively in exact 64-bit integer nanometres (int64_t Paths64).
// Zero floating-point scaling or rounding in Boolean operations.

#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <vector>

#include "clipper2/clipper.h"

using namespace Clipper2Lib;

namespace {

Paths64 unpack_paths(
    int32_t num_paths,
    const int32_t* path_lengths,
    const int64_t* coords_xy) {
  Paths64 paths;
  if (num_paths <= 0 || !path_lengths || !coords_xy) return paths;
  paths.reserve(static_cast<size_t>(num_paths));
  size_t offset = 0;
  for (int32_t i = 0; i < num_paths; ++i) {
    int32_t len = path_lengths[i];
    Path64 p;
    if (len > 0) {
      p.reserve(static_cast<size_t>(len));
      for (int32_t j = 0; j < len; ++j) {
        p.emplace_back(coords_xy[offset], coords_xy[offset + 1]);
        offset += 2;
      }
    }
    paths.push_back(std::move(p));
  }
  return paths;
}

struct PolygonRec {
  Path64 exterior;
  std::vector<Path64> holes;
};

void collect_polytree(const PolyPath64& node, std::vector<PolygonRec>& out) {
  for (size_t i = 0; i < node.Count(); ++i) {
    const PolyPath64* child = node[i];
    if (!child) continue;
    if (!child->IsHole()) {
      PolygonRec rec;
      rec.exterior = child->Polygon();
      for (size_t h = 0; h < child->Count(); ++h) {
        const PolyPath64* hole_node = (*child)[h];
        if (!hole_node) continue;
        rec.holes.push_back(hole_node->Polygon());
        // Nested islands inside holes become top-level polygons
        collect_polytree(*hole_node, out);
      }
      if (rec.exterior.size() >= 3) {
        out.push_back(std::move(rec));
      }
    } else {
      collect_polytree(*child, out);
    }
  }
}

// Flat serialized buffer format (all int64_t):
// [num_polygons]
// For each polygon:
//   [ext_len, x0, y0, ..., num_holes, h0_len, hx0, hy0, ...]
int64_t* serialize_polygons(const std::vector<PolygonRec>& polys, int64_t* out_len) {
  std::vector<int64_t> buf;
  buf.push_back(static_cast<int64_t>(polys.size()));
  for (const auto& poly : polys) {
    buf.push_back(static_cast<int64_t>(poly.exterior.size()));
    for (const auto& pt : poly.exterior) {
      buf.push_back(pt.x);
      buf.push_back(pt.y);
    }
    buf.push_back(static_cast<int64_t>(poly.holes.size()));
    for (const auto& hole : poly.holes) {
      buf.push_back(static_cast<int64_t>(hole.size()));
      for (const auto& pt : hole) {
        buf.push_back(pt.x);
        buf.push_back(pt.y);
      }
    }
  }
  *out_len = static_cast<int64_t>(buf.size());
  auto* mem = static_cast<int64_t*>(std::malloc(buf.size() * sizeof(int64_t)));
  if (!mem) {
    *out_len = 0;
    return nullptr;
  }
  std::memcpy(mem, buf.data(), buf.size() * sizeof(int64_t));
  return mem;
}

}  // namespace

extern "C" {

// op: 0=Union, 1=Difference, 2=Intersection, 3=Xor
// fill_rule: 0=NonZero, 1=EvenOdd, 2=Positive
int64_t* clipper2_boolean_polytree64(
    int32_t op,
    int32_t fill_rule,
    int32_t n_subj,
    const int32_t* subj_lens,
    const int64_t* subj_xy,
    int32_t n_clip,
    const int32_t* clip_lens,
    const int64_t* clip_xy,
    int64_t* out_len) {
  Paths64 subj = unpack_paths(n_subj, subj_lens, subj_xy);
  Paths64 clip = unpack_paths(n_clip, clip_lens, clip_xy);

  ClipType ct = ClipType::Union;
  if (op == 1) ct = ClipType::Difference;
  else if (op == 2) ct = ClipType::Intersection;
  else if (op == 3) ct = ClipType::Xor;

  FillRule fr = FillRule::NonZero;
  if (fill_rule == 1) fr = FillRule::EvenOdd;
  else if (fill_rule == 2) fr = FillRule::Positive;

  Clipper64 clipper;
  clipper.PreserveCollinear(false);
  if (!subj.empty()) clipper.AddSubject(subj);
  if (!clip.empty()) clipper.AddClip(clip);

  PolyTree64 tree;
  Paths64 open_paths;
  if (!clipper.Execute(ct, fr, tree, open_paths)) {
    *out_len = 0;
    return nullptr;
  }

  std::vector<PolygonRec> polys;
  collect_polytree(tree, polys);
  return serialize_polygons(polys, out_len);
}

// Inflate/offset integer-nm paths (join_type: 0=Round, 1=Miter, 2=Square; end_type: 0=Polygon, 1=Round, 2=Square, 3=Butt)
int64_t* clipper2_inflate_polytree64(
    int32_t n_paths,
    const int32_t* path_lens,
    const int64_t* path_xy,
    double delta_nm,
    int32_t join_type,
    int32_t end_type,
    double arc_tolerance_nm,
    int64_t* out_len) {
  Paths64 paths = unpack_paths(n_paths, path_lens, path_xy);
  JoinType jt = JoinType::Round;
  if (join_type == 1) jt = JoinType::Miter;
  else if (join_type == 2) jt = JoinType::Square;

  EndType et = EndType::Polygon;
  if (end_type == 1) et = EndType::Round;
  else if (end_type == 2) et = EndType::Square;
  else if (end_type == 3) et = EndType::Butt;

  Paths64 inflated = InflatePaths(paths, delta_nm, jt, et, 2.0, arc_tolerance_nm);

  Clipper64 clipper;
  clipper.PreserveCollinear(false);
  if (!inflated.empty()) clipper.AddSubject(inflated);
  PolyTree64 tree;
  Paths64 open_paths;
  if (!clipper.Execute(ClipType::Union, FillRule::NonZero, tree, open_paths)) {
    *out_len = 0;
    return nullptr;
  }
  std::vector<PolygonRec> polys;
  collect_polytree(tree, polys);
  return serialize_polygons(polys, out_len);
}

void clipper2_free_buffer(int64_t* ptr) {
  std::free(ptr);
}

}  // extern "C"
