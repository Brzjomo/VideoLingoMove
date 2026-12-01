"""并发度解析：API 与本地分开，兼容旧 max_workers。"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import workers  # noqa: E402


def resolve(values, func, explicit=None):
    with mock.patch.object(workers, "load_key_or",
                           side_effect=lambda key, default=None: values.get(key, default)):
        return func(explicit)


class TestApiWorkers(unittest.TestCase):
    def test_default_is_eight(self):
        self.assertEqual(resolve({}, workers.api_workers), 8)

    def test_config_value(self):
        self.assertEqual(resolve({"api.max_workers": 3}, workers.api_workers), 3)

    def test_clamped_to_range(self):
        self.assertEqual(resolve({"api.max_workers": 0}, workers.api_workers), 8)
        self.assertEqual(resolve({"api.max_workers": 999}, workers.api_workers), 999)
        self.assertEqual(resolve({"api.max_workers": 99_999}, workers.api_workers), 2500)
        self.assertEqual(resolve({"api.max_workers": 2500}, workers.api_workers), 2500)

    def test_explicit_wins(self):
        self.assertEqual(resolve({"api.max_workers": 3}, workers.api_workers, explicit=6), 6)

    def test_legacy_reasonable_value(self):
        self.assertEqual(resolve({"max_workers": 4}, workers.api_workers), 4)

    def test_legacy_1000_is_ignored(self):
        self.assertEqual(resolve({"max_workers": 1000}, workers.api_workers), 8)

    def test_new_key_wins_over_legacy(self):
        values = {"api.max_workers": 2, "max_workers": 4}
        self.assertEqual(resolve(values, workers.api_workers), 2)

    def test_bad_value_falls_back(self):
        self.assertEqual(resolve({"api.max_workers": "abc"}, workers.api_workers), 8)


class TestLocalWorkers(unittest.TestCase):
    def test_default_uses_cpu_count(self):
        with mock.patch.object(workers.os, "cpu_count", return_value=16):
            self.assertEqual(resolve({}, workers.local_workers), 8)
        with mock.patch.object(workers.os, "cpu_count", return_value=4):
            self.assertEqual(resolve({}, workers.local_workers), 4)

    def test_config_value(self):
        self.assertEqual(resolve({"local.max_workers": 2}, workers.local_workers), 2)

    def test_explicit(self):
        self.assertEqual(resolve({}, workers.local_workers, explicit=1), 1)


if __name__ == "__main__":
    unittest.main()
