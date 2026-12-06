"""A reinstall gets a fresh broker credential (plan §18.3): the token of a removed install, or one rotated
away from, never authenticates again under the same app id."""
from unittest import mock

from django.test import TestCase

from broker import tokens
from broker.models import AppInstall, RetiredGeneration

from .base import make_install


def draws(*values):
    """``tokens.randbelow`` returning offsets that give these generations, in order."""
    it = iter(v - tokens.GENERATION_MIN for v in values)
    return mock.patch.object(tokens, "randbelow", side_effect=lambda n: next(it))


class FreshCredentialTests(TestCase):
    def test_a_reinstall_gets_a_new_token_and_the_old_one_stops_working(self):
        first = make_install("hello")
        old_token = tokens.token_for(first)
        self.assertEqual(tokens.authenticate(old_token), first)
        first.delete()
        again = make_install("hello")
        self.assertNotEqual(again.generation, first.generation)
        self.assertIsNone(tokens.authenticate(old_token))
        self.assertEqual(tokens.authenticate(tokens.token_for(again)), again)

    def test_a_queryset_delete_retires_too(self):
        first = make_install("hello")
        AppInstall.objects.filter(app_id="hello").delete()
        self.assertTrue(RetiredGeneration.objects.filter(app_id="hello", generation=first.generation).exists())

    def test_a_draw_that_hits_a_retired_generation_draws_again(self):
        g1, g2 = tokens.GENERATION_MIN + 7, tokens.GENERATION_MIN + 8
        with draws(g1):
            first = make_install("hello")
        first.delete()
        with draws(g1, g2):
            again = make_install("hello")
        self.assertEqual(again.generation, g2)

    def test_a_generation_rotated_away_earlier_is_never_issued_again(self):
        g1, g2, g3 = (tokens.GENERATION_MIN + n for n in (1, 2, 3))
        with draws(g1):
            install = make_install("hello")
        with draws(g2):
            old, new = tokens.rotate(install)
        install.generation, install.settings_pending, install.previous_generation = new, True, old
        install.save(update_fields=["generation", "settings_pending", "previous_generation"])
        self.assertTrue(tokens.confirm_token(install, g2))  # g1 retired here, while the row lives
        install.delete()  # g2 retired here
        with draws(g1, g2, g3):
            again = make_install("hello")
        self.assertEqual(again.generation, g3)

    def test_rotate_never_returns_the_current_or_pending_previous_generation(self):
        g1, g2, g3 = (tokens.GENERATION_MIN + n for n in (1, 2, 3))
        with draws(g1):
            install = make_install("hello")
        install.previous_generation = g2
        with draws(g1, g2, g3):
            self.assertEqual(tokens.rotate(install), (g1, g3))

    def test_the_top_of_the_range_fits_the_column_and_authenticates(self):
        with draws(tokens.GENERATION_MAX):
            install = make_install("hello")
        install.refresh_from_db()
        self.assertEqual(install.generation, 2 ** 31 - 1)
        self.assertEqual(tokens.authenticate(tokens.token_for(install)), install)

    def test_draws_stay_in_range(self):
        with mock.patch.object(tokens, "randbelow", return_value=0):
            self.assertEqual(tokens._draw(), tokens.GENERATION_MIN)
        bound = tokens.GENERATION_MAX - tokens.GENERATION_MIN + 1
        with mock.patch.object(tokens, "randbelow", side_effect=lambda n: n - 1) as rb:
            self.assertEqual(tokens._draw(), tokens.GENERATION_MAX)
            self.assertEqual(rb.call_args[0][0], bound)

    def test_generations_from_before_the_rule_are_never_drawn(self):
        """Installs made before this fix counted up from 1: the draw range starts far above them."""
        for _ in range(200):
            self.assertGreaterEqual(tokens.reserve_generation("hello"), tokens.GENERATION_MIN)

    def test_no_free_generation_is_an_error_not_a_reuse(self):
        g = tokens.GENERATION_MIN + 5
        tokens.retire("hello", g)
        with mock.patch.object(tokens, "randbelow", return_value=5):
            with self.assertRaises(tokens.NoGeneration):
                tokens.reserve_generation("hello")
