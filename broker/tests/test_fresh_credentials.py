"""A reinstall or a rotation gets a fresh broker credential (plan §18.3): every generation an app id is
given is recorded when drawn (``IssuedGeneration``), so the token of a removed install, or one rotated
away from by any path, never authenticates again under the same app id."""
import io
import threading
from unittest import mock

from django.core.management import call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase

from broker import tokens
from broker.models import AppInstall, IssuedGeneration

from .base import make_install


def draws(*values):
    """``tokens.randbelow`` returning offsets that give these generations, in order."""
    it = iter(v - tokens.GENERATION_MIN for v in values)
    return mock.patch.object(tokens, "randbelow", side_effect=lambda n: next(it))


def issued(app_id="hello"):
    return set(IssuedGeneration.objects.filter(app_id=app_id).values_list("generation", flat=True))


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

    def test_a_generation_is_recorded_when_drawn_not_later(self):
        g1 = tokens.GENERATION_MIN + 3
        with draws(g1):
            install = make_install("hello")
        self.assertIn(g1, issued())  # before any confirm, put-back or uninstall
        AppInstall.objects.filter(app_id="hello").delete()  # a queryset delete loses nothing either
        self.assertIn(g1, issued())

    def test_a_forced_collision_with_a_generation_rotated_away_long_ago_draws_again(self):
        g1, g2, g3, g4 = (tokens.GENERATION_MIN + n for n in (1, 2, 3, 4))
        with draws(g1):
            install = make_install("hello")
        with draws(g2):
            old, new = tokens.rotate(install)  # g1 rotated away from
        AppInstall.objects.filter(pk=install.pk).update(generation=new)
        with draws(g3):
            tokens.rotate(AppInstall.objects.get(pk=install.pk))  # never saved: still burned
        install.delete()
        with draws(g1, g2, g3, g4):
            again = make_install("hello")
        self.assertEqual(again.generation, g4)

    def test_an_interrupted_confirmation_loses_nothing(self):
        g1, g2, g3 = (tokens.GENERATION_MIN + n for n in (1, 2, 3))
        with draws(g1):
            install = make_install("hello")
        with draws(g2):
            old, new = tokens.rotate(install)
        AppInstall.objects.filter(pk=install.pk).update(generation=new, settings_pending=True,
                                                         previous_generation=old)
        # The hub dies before confirm_token: the row still says pending; uninstall it like that.
        AppInstall.objects.get(pk=install.pk).delete()
        with draws(g1, g2, g3):
            self.assertEqual(make_install("hello").generation, g3)

    def test_a_cli_rotation_while_a_change_is_pending_keeps_what_the_app_runs(self):
        g1, g2, g3, g4 = (tokens.GENERATION_MIN + n for n in (1, 2, 3, 4))
        with draws(g1):
            install = make_install("hello")
        AppInstall.objects.filter(pk=install.pk).update(generation=g2, settings_pending=True, previous_generation=g1)
        tokens.record("hello", g2)
        with draws(g2, g3):  # g2 (pending, never confirmed) collides and is skipped
            call_command("broker_app", "hello", "--rotate", stdout=io.StringIO())
        row = AppInstall.objects.get(pk=install.pk)
        self.assertEqual((row.generation, row.previous_generation, row.settings_pending), (g3, g1, True))
        self.assertTrue({g1, g2, g3} <= issued())
        row.delete()
        with draws(g1, g2, g3, g4):
            self.assertEqual(make_install("hello").generation, g4)

    def test_a_put_back_never_gives_the_put_back_generation_out_again(self):
        from broker import services

        g1, g2, g3 = (tokens.GENERATION_MIN + n for n in (1, 2, 3))
        with draws(g1):
            install = make_install("hello")
        with draws(g2):
            old, new = tokens.rotate(install)
        install.generation, install.settings_pending, install.previous_generation = new, True, old
        install.save(update_fields=["generation", "settings_pending", "previous_generation"])
        services._put_back_generation(install, old)
        with draws(g2, g3):
            self.assertEqual(tokens.rotate(AppInstall.objects.get(pk=install.pk))[1], g3)

    def test_generations_an_older_image_made_are_recorded_before_a_draw(self):
        """An install row written by the previous image (generation counted up from 1, unrecorded)."""
        install = make_install("hello")
        AppInstall.objects.filter(pk=install.pk).update(generation=7, previous_generation=6)
        IssuedGeneration.objects.filter(app_id="hello").delete()
        tokens.reserve_generation("hello")
        self.assertTrue({6, 7} <= issued())

    def test_the_top_of_the_range_fits_the_column_and_authenticates(self):
        with draws(tokens.GENERATION_MAX):
            install = make_install("hello")
        install.refresh_from_db()
        self.assertEqual(install.generation, 2 ** 31 - 1)
        self.assertEqual(tokens.authenticate(tokens.token_for(install)), install)
        self.assertIn(2 ** 31 - 1, issued())

    def test_draws_stay_in_range(self):
        with mock.patch.object(tokens, "randbelow", return_value=0):
            self.assertEqual(tokens._draw(), tokens.GENERATION_MIN)
        bound = tokens.GENERATION_MAX - tokens.GENERATION_MIN + 1
        with mock.patch.object(tokens, "randbelow", side_effect=lambda n: n - 1) as rb:
            self.assertEqual(tokens._draw(), tokens.GENERATION_MAX)
            self.assertEqual(rb.call_args[0][0], bound)
        with mock.patch.object(tokens, "randbelow", side_effect=[bound, bound - 1]):  # one past the end: skipped
            self.assertEqual(tokens.reserve_generation("other"), tokens.GENERATION_MAX)

    def test_generations_from_before_the_rule_are_never_drawn(self):
        """Installs made before this fix counted up from 1: the draw range starts far above them."""
        for _ in range(200):
            self.assertGreaterEqual(tokens.reserve_generation("hello"), tokens.GENERATION_MIN)

    def test_no_free_generation_is_an_error_not_a_reuse(self):
        g = tokens.GENERATION_MIN + 5
        tokens.record("hello", g)
        with mock.patch.object(tokens, "randbelow", return_value=5):
            with self.assertRaises(tokens.NoGeneration):
                tokens.reserve_generation("hello")


class ConcurrentDrawTests(TransactionTestCase):
    def test_two_concurrent_draws_of_the_same_number_never_both_get_it(self):
        if connection.vendor != "postgresql":
            self.skipTest("needs real concurrent transactions")
        g1, g2 = tokens.GENERATION_MIN + 1, tokens.GENERATION_MIN + 2
        barrier = threading.Barrier(2)
        got, lock = [], threading.Lock()
        seq = iter([1, 1, 2, 2])  # both threads draw g1 first
        seq_lock = threading.Lock()

        def rb(n):
            with seq_lock:
                return next(seq)

        def worker():
            from django.db import connection as conn, transaction
            try:
                barrier.wait(5)
                with transaction.atomic():
                    g = tokens.reserve_generation("hello")
                with lock:
                    got.append(g)
            finally:
                conn.close()

        with mock.patch.object(tokens, "randbelow", side_effect=rb):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(20)
        self.assertEqual(sorted(got), [g1, g2])