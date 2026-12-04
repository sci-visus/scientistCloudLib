"""Saved view prefs, the shared transfer window, transects, and streamline seeds."""
import os
import sys
import unittest

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scientistCloudLib.SCLib_Dashboards.SCDash_openvisus_load import (  # noqa: E402
    apply_openvisus_view_prefs,
    load_dataset_view_prefs,
    normalize_view_prefs,
    user_owns_dataset,
    view_prefs_to_openvisus_config,
)
from scientistCloudLib.SCLib_Dashboards.SCDash_volume_explorer import (  # noqa: E402
    align_volume_axes,
    axis_ranges_from_slice_box,
    apply_opacity_window,
    find_velocity,
    fraction_point,
    initial_window,
    clamp_layer,
    layer_count,
    logic_window_from_view,
    map_offset,
    mask_to_window,
    mirror_x_for_slice_view,
    opacity_nodes,
    orient_box_read,
    plane_from_read,
    plane_from_volume,
    palette_family,
    quality_for_box,
    sample_curtain,
    seeds_for_streamlines,
    volume_spacing,
    transect_image,
    transect_polyline,
    window_from_selection,
)


class ViewPrefsTests(unittest.TestCase):
    def test_user_range_becomes_palette_range(self):
        prefs = normalize_view_prefs({
            "direction": "2",
            "offset": "9",
            "timestep": 4,
            "palette": "Inferno256",
            "colormap": "linear",
            "range_mode": "user",
            "range_min": "39",
            "range_max": "34.5",
            "auto_res": "true",
            "ignored": "nope",
        })
        self.assertEqual(prefs["direction"], 2)
        self.assertEqual(prefs["range_min"], 34.5)
        self.assertEqual(prefs["range_max"], 39.0)
        self.assertNotIn("ignored", prefs)
        config = view_prefs_to_openvisus_config("https://example.test/visus.idx", prefs)
        entry = config["datasets"][0]
        self.assertEqual(entry["palette-range"], [34.5, 39.0])
        self.assertEqual(entry["palette"], "Inferno256")
        self.assertEqual(entry["timestep"], 4)
        self.assertEqual(entry["color-mapper-type"], "linear")
        self.assertTrue(entry["view-dep"])

    def test_dynamic_range_is_not_locked(self):
        prefs = normalize_view_prefs({
            "range_mode": "dynamic",
            "range_min": 1,
            "range_max": 2,
        })
        entry = view_prefs_to_openvisus_config("local.idx", prefs)["datasets"][0]
        self.assertNotIn("palette-range", entry)

    def test_public_link_loads_owner_saved_view(self):
        class Collection:
            def __init__(self):
                self.docs = [{
                    "uuid": "mongo-1",
                    "user": "owner@example.com",
                    "google_drive_link": "https://example.test/mod_visus?dataset=lk2160",
                    "view_prefs": {"direction": 1, "timestep": 12, "palette": "Viridis256"},
                }]

            def find_one(self, query, projection=None):
                for doc in self.docs:
                    if all(doc.get(key) == value for key, value in query.items()):
                        return doc
                return None

        collection = Collection()
        link = "https://example.test/mod_visus?dataset=lk2160"
        prefs = load_dataset_view_prefs(collection, link)
        self.assertEqual(prefs["direction"], 1)
        self.assertEqual(prefs["timestep"], 12)
        self.assertEqual(load_dataset_view_prefs(collection, "mongo-1")["timestep"], 12)
        self.assertIsNone(load_dataset_view_prefs(collection, "missing"))

    def test_view_box_is_kept_and_maps_back_onto_the_slice(self):
        prefs = normalize_view_prefs({
            "direction": 2,
            "slice_box": {"x": [0.25, 0.5], "y": [0.1, 0.4], "ignored": 1},
            "depth_box": [40, 10],
            "depth_axis": "1",
            "depth_zero_top": False,
            "camera": {"position": [1, 2, 3]},
        })
        self.assertEqual(prefs["slice_box"], {"x": [0.25, 0.5], "y": [0.1, 0.4]})
        self.assertEqual(prefs["depth_box"], [40, 10])
        self.assertEqual(prefs["depth_axis"], 1)
        self.assertFalse(prefs["depth_zero_top"])
        self.assertNotIn("camera", prefs)
        empty = normalize_view_prefs({"direction": 2, "slice_box": {"x": [0, 0], "y": [0, 1]}})
        self.assertNotIn("slice_box", empty)
        x_range, y_range = axis_ranges_from_slice_box(prefs["slice_box"], 101, 201)
        self.assertEqual(x_range, [50.0, 100.0])
        self.assertEqual(y_range, [40.0, 10.0])

    def test_polyline_and_transfer_curve_round_trip(self):
        prefs = normalize_view_prefs({
            "polyline": [
                {"row": 0.1, "col": 0.2},
                {"row": 0.8, "col": 0.9},
                {"row": "bad", "col": 0.1},
            ],
            "transfer_function": {
                "palette": "Viridis256",
                "window": [31.1, 38.5],
                "preset": "Viridis (matplotlib)",
                "shadow": "0",
                "edge": "1",
                "user_preset": False,
                "gaussians": [
                    {"position": 0.4, "height": 0.8, "width": 0.3, "xBias": 0.1, "yBias": 0},
                    {"position": 0.7, "height": 1, "width": 0.2},
                ],
            },
        })
        self.assertEqual(len(prefs["polyline"]), 2)
        self.assertEqual(prefs["polyline"][0], {"row": 0.1, "col": 0.2})
        curve = prefs["transfer_function"]
        self.assertEqual(len(curve["gaussians"]), 2)
        self.assertEqual(curve["gaussians"][1]["xBias"], 0.0)
        self.assertEqual(curve["edge"], "1")
        self.assertFalse(curve["user_preset"])
        self.assertIsNone(normalize_view_prefs({"polyline": [{"row": 0.2, "col": 0.2}]}))

    def test_owner_check_rejects_public_sessions(self):
        doc = {"user": "owner@example.com", "user_email": "owner@example.com"}
        self.assertTrue(user_owns_dataset(doc, "Owner@Example.com"))
        self.assertFalse(user_owns_dataset(doc, None))
        self.assertFalse(user_owns_dataset(doc, "auth0_session_user"))
        self.assertFalse(user_owns_dataset(doc, "other@example.com"))

    def test_apply_clamps_offset_and_sets_user_range(self):
        class View:
            def __init__(self):
                self.calls = []

            def setDirection(self, value):
                self.calls.append(("direction", value))

            def getOffsetStartEnd(self):
                return 0, 10, 1

            def setOffset(self, value):
                self.calls.append(("offset", value))

            def setPaletteRange(self, value):
                self.calls.append(("range", tuple(value)))

            def setPaletteRangeMode(self, value):
                self.calls.append(("mode", value))

        view = View()
        apply_openvisus_view_prefs(view, {
            "direction": 1,
            "offset": 40,
            "range_mode": "user",
            "range_min": 2,
            "range_max": 8,
        })
        self.assertIn(("direction", 1), view.calls)
        self.assertIn(("offset", 10.0), view.calls)
        self.assertIn(("range", (2.0, 8.0)), view.calls)
        self.assertIn(("mode", "user"), view.calls)


class VolumeExplorerTests(unittest.TestCase):
    def test_velocity_detection(self):
        self.assertEqual(
            find_velocity([
                {"name": "salinity", "ncomponents": 1},
                {"name": "U", "ncomponents": 1},
                {"name": "V", "ncomponents": 1},
                {"name": "W", "ncomponents": 1},
            ]),
            {"kind": "components", "names": ["U", "V", "W"]},
        )
        self.assertEqual(
            find_velocity([{"name": "velocity", "ncomponents": 3}]),
            {"kind": "vector", "names": ["velocity"]},
        )
        self.assertIsNone(find_velocity([{"name": "salinity", "ncomponents": 1}]))

    def test_coarse_axes_follow_logic(self):
        stored = np.zeros((8, 20, 30), dtype=np.float32)
        stored[0, 0, 0] = 7
        aligned = align_volume_axes(stored, (300, 200, 80))
        self.assertEqual(aligned.shape, (30, 20, 8))
        self.assertEqual(float(aligned[0, 0, 0]), 7.0)
        already = align_volume_axes(np.zeros((30, 20, 8)), (300, 200, 80))
        self.assertEqual(already.shape, (30, 20, 8))

    def test_curtain_runs_start_to_end_with_zero_first(self):
        volume = np.zeros((4, 5, 6), dtype=np.float32)
        for depth in range(6):
            volume[:, :, depth] = depth
        image, distance = sample_curtain(volume, 2, [(0, 0, 0), (3, 4, 0)])
        self.assertEqual(image.shape[0], 6)
        self.assertGreaterEqual(image.shape[1], 2)
        self.assertTrue(np.allclose(image[:, 0], np.arange(6)))
        self.assertTrue(np.allclose(image[:, -1], np.arange(6)))
        self.assertEqual(float(distance[0]), 0.0)
        self.assertGreater(float(distance[-1]), float(distance[0]))

    def test_volume_box_follows_the_slice_and_depth_view(self):
        box = logic_window_from_view(
            (100, 50, 90),
            2,
            2,
            {"x": [0.25, 0.5], "y": [0.0, 1.0]},
            [10, 20],
        )
        self.assertEqual(box, [[25, 0, 10], [50, 50, 21]])
        full = logic_window_from_view((100, 50, 90), 2, 2, None, None)
        self.assertEqual(full, [[0, 0, 0], [100, 50, 90]])
        raw = np.zeros((4, 5, 6), dtype=np.float32)
        raw[0, 1, 2] = 9
        ordered = orient_box_read(raw)
        self.assertEqual(ordered.shape, (6, 5, 4))
        self.assertEqual(float(ordered[2, 1, 0]), 9.0)
        self.assertEqual(quality_for_box([[0, 0, 0], [200, 200, 200]], 0, limit=1_000_000), -3)
        mirrored = mirror_x_for_slice_view(ordered)
        self.assertEqual(mirrored.shape, ordered.shape)
        self.assertEqual(float(mirrored[3, 1, 0]), 9.0)
        self.assertEqual(float(mirrored[2, 1, 0]), 0.0)

    def test_plane_keeps_openvisus_order(self):
        upright = np.arange(6, dtype=np.float32).reshape(2, 3)
        kept = plane_from_read(upright, 2)
        self.assertEqual(kept.shape, (2, 3))
        self.assertEqual(float(kept[1, 2]), 5.0)
        # toNumPy puts the Z singleton first: (1, Y, X). That order stays.
        leading = np.zeros((1, 7, 5), dtype=np.float32)
        leading[0, 2, 1] = 3
        flat = plane_from_read(leading, 2)
        self.assertEqual(flat.shape, (7, 5))
        self.assertEqual(float(flat[2, 1]), 3.0)
        # The same layer with the singleton on the end is the swapped order.
        trailing = np.zeros((5, 7, 1), dtype=np.float32)
        trailing[1, 2, 0] = 4
        flat = plane_from_read(trailing, 2)
        self.assertEqual(flat.shape, (7, 5))
        self.assertEqual(float(flat[2, 1]), 4.0)
        volume = np.zeros((6, 4, 3), dtype=np.float32)
        volume[1, 2, 0] = 8
        layer = plane_from_volume(volume, 2, 0)
        self.assertEqual(layer.shape, (4, 6))
        self.assertEqual(float(layer[2, 1]), 8.0)

    def test_depth_axis_is_thick_enough_to_read_as_a_volume(self):
        spacing = volume_spacing((400, 500, 30), 2)
        self.assertEqual(spacing[0], 1.0)
        self.assertGreater(spacing[2] * 30, 200)

    def test_transect_reads_depth(self):
        volume = np.zeros((4, 5, 6), dtype=np.float32)
        for depth in range(6):
            volume[:, :, depth] = depth
        image = transect_image(volume, 2, (0, 0), (3, 4), samples=4)
        self.assertEqual(image.shape, (6, 4))
        self.assertTrue(np.allclose(image[:, 0], np.arange(6)))
        self.assertTrue(np.allclose(image[:, -1], np.arange(6)))
        curtain = transect_polyline(volume, 2, [(0, 0), (3, 0), (3, 4)], max_samples=8)
        self.assertEqual(curtain.shape[0], 6)
        self.assertGreaterEqual(curtain.shape[1], 3)
        self.assertTrue(np.allclose(curtain[:, 0], np.arange(6)))

    def test_window_hides_outside_values(self):
        image = np.array([[0.0, 5.0], [10.0, 15.0]], dtype=np.float32)
        masked = mask_to_window(image, 4, 11)
        self.assertTrue(np.isnan(masked[0, 0]))
        self.assertTrue(np.isnan(masked[1, 1]))
        self.assertEqual(float(masked[0, 1]), 5.0)
        windowed, nodata = apply_opacity_window(image, 4, 11)
        self.assertLess(nodata, 4)
        self.assertEqual(float(windowed[0, 0]), nodata)
        self.assertEqual(float(windowed[0, 1]), 5.0)
        nodes = opacity_nodes(nodata, 4, 11)
        self.assertEqual(nodes[0]["y"], 0.0)
        self.assertEqual(nodes[1]["x"], 4.0)

    def test_saved_window_and_seeds(self):
        vmin, vmax = initial_window(
            {"range_mode": "user", "range_min": 34.5, "range_max": 39},
            0,
            100,
        )
        self.assertEqual((vmin, vmax), (34.5, 39.0))
        self.assertEqual(palette_family("Inferno256"), "Inferno")
        self.assertEqual(map_offset(10, 21, 11), 5)
        self.assertEqual(layer_count((320, 240, 80), 2), 80)
        self.assertEqual(layer_count((320, 240, 80), 0), 320)
        self.assertEqual(clamp_layer(80, 80), 79)
        self.assertEqual(clamp_layer(12, 80), 12)
        self.assertEqual(window_from_selection({"range": {"x": [12, 4]}}, 0, 20), [4.0, 12.0])
        self.assertEqual(window_from_selection({"points": [{"x": 2}, {"x": 9}]}, 0, 20), [2.0, 9.0])
        self.assertIsNone(window_from_selection(None))
        point = fraction_point((0, 10), (1, 11), (1, 21, 5), 0)
        self.assertEqual(point, (20.0, 0.0))
        seeds = seeds_for_streamlines((8, 8, 8), 2, 3, (1, 1), (4, 2), rake=3)
        self.assertEqual(len(seeds), 3)
        self.assertTrue(all(seed[2] == 3 for seed in seeds))
        rake = seeds_for_streamlines((9, 9, 9), 2, 1)
        self.assertGreaterEqual(len(rake), 2)


if __name__ == "__main__":
    unittest.main()
