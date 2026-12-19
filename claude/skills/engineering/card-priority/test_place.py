import unittest

from place import check_full_order, position_between


class PositionBetweenTest(unittest.TestCase):
    def test_between_two_cards_is_the_middle(self):
        self.assertEqual(position_between(100, 300), 200)

    def test_top_of_list_is_half_of_first(self):
        self.assertEqual(position_between(None, 100), 50)

    def test_bottom_of_list_follows_last(self):
        self.assertEqual(position_between(100, None), 100 + 65536)

    def test_empty_list(self):
        self.assertEqual(position_between(None, None), 65536)


class CheckFullOrderTest(unittest.TestCase):
    def test_accepts_every_card_once(self):
        check_full_order(["b", "a"], ["a", "b"])

    def test_rejects_missing_card(self):
        with self.assertRaisesRegex(SystemExit, r"빠진 카드 \['b'\]"):
            check_full_order(["a"], ["a", "b"])

    def test_rejects_card_from_another_list(self):
        with self.assertRaisesRegex(SystemExit, r"리스트에 없는 카드 \['c'\]"):
            check_full_order(["a", "b", "c"], ["a", "b"])

    def test_rejects_repeated_card(self):
        with self.assertRaisesRegex(SystemExit, r"두 번 쓴 카드 \['a'\]"):
            check_full_order(["a", "a", "b"], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
