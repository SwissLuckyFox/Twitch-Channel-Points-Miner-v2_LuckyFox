import time
import unittest
from unittest.mock import Mock, patch

import requests

from TwitchChannelPointsMiner.classes.Exceptions import StreamerIsOfflineException
from TwitchChannelPointsMiner.classes.Settings import Priority
from TwitchChannelPointsMiner.classes.entities.Campaign import Campaign
from TwitchChannelPointsMiner.classes.Twitch import (
    Twitch,
    WATCH_STREAK_MINUTES,
    WATCH_REASONS,
    describe_watch_change,
)
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.classes.entities.Stream import Stream

STREAK = WATCH_REASONS[Priority.STREAK]
SUB = WATCH_REASONS[Priority.SUBSCRIBED]
ORDER = WATCH_REASONS[Priority.ORDER]


def online(name):
    streamer = Streamer(name, settings=StreamerSettings(claim_drops=True))
    streamer.is_online = True
    return streamer


class DescribeWatchChangeTests(unittest.TestCase):
    def test_no_message_when_nothing_changes(self):
        alice = online("alice")
        self.assertIsNone(
            describe_watch_change({"alice": (alice, SUB)}, {"alice": (alice, SUB)})
        )
        self.assertIsNone(describe_watch_change({}, {}))

    def test_switch_to_catch_a_streak(self):
        alice, bob, carol = online("alice"), online("bob"), online("carol")
        message = describe_watch_change(
            {"alice": (alice, SUB), "bob": (bob, ORDER)},
            {"carol": (carol, STREAK), "alice": (alice, SUB)},
        )
        self.assertIn("Stopped mining bob: a higher priority channel took the slot", message)
        self.assertIn("Started mining carol: watch streak", message)
        self.assertIn("Mining now: carol (watch streak), alice (subscription points bonus)", message)

    def test_back_after_streak_collected(self):
        alice, carol = online("alice"), online("carol")
        carol.stream.watch_streak_missing = False
        message = describe_watch_change(
            {"carol": (carol, STREAK)}, {"alice": (alice, SUB)}
        )
        self.assertIn("Stopped mining carol: watch streak collected", message)
        self.assertIn("Started mining alice: subscription points bonus", message)

    def test_time_limit_does_not_claim_reward_was_collected(self):
        alice = online("alice")
        alice.stream.minute_watched = WATCH_STREAK_MINUTES
        message = describe_watch_change({"alice": (alice, STREAK)}, {})
        self.assertIn("watch-time limit reached (reward not confirmed)", message)
        self.assertNotIn("watch streak collected", message)

    def test_offline_and_nothing_left(self):
        alice = online("alice")
        alice.is_online = False
        message = describe_watch_change({"alice": (alice, ORDER)}, {})
        self.assertIn("Stopped mining alice: went offline", message)
        self.assertIn("Mining now: nothing", message)

    def test_reason_change_for_same_channel(self):
        alice = online("alice")
        message = describe_watch_change({"alice": (alice, ORDER)}, {"alice": (alice, STREAK)})
        self.assertIn("Still mining alice, now for: watch streak (was: streamer list priority)", message)


class StreakWatchLoopTests(unittest.TestCase):
    def run_iteration(self, streamers, priority, response=None, after_request=None):
        twitch = Twitch.__new__(Twitch)
        twitch.running = True
        twitch.user_agent = "test"
        targets = []

        def report_targets(previous, current):
            targets.append(current)
            return current

        def stop(*args, **kwargs):
            if not twitch.running:
                return
            twitch.running = False
            if after_request is not None:
                after_request()

        response = response if response is not None else Mock(status_code=204)
        responses = response if isinstance(response, list) else [response]
        with patch.object(
            Twitch, "check_streamer_online"
        ), patch.object(
            Twitch, "_Twitch__log_watch_targets", side_effect=report_targets
        ), patch.object(
            Twitch, "_Twitch__report_video", side_effect=stop
        ), patch.object(
            Twitch, "_Twitch__chuncked_sleep", side_effect=stop
        ), patch.object(
            Twitch, "_Twitch__check_connection_handler"
        ), patch.object(
            Streamer, "__str__", lambda self: self.username
        ), patch(
            "TwitchChannelPointsMiner.classes.Twitch.requests.post",
            side_effect=responses,
        ):
            twitch.send_minute_watched_events(streamers, priority)
        self.assertEqual(len(targets), 1)
        return targets[0]

    def test_streak_priority_uses_fifteen_watched_minute_cutoff(self):
        for minutes, expected in [(8, True), (14.99, True), (15, False)]:
            with self.subTest(minutes=minutes):
                alice = online("alice")
                alice.settings.watch_streak = True
                alice.stream.minute_watched = minutes
                targets = self.run_iteration([alice], [Priority.STREAK])
                self.assertEqual("alice" in targets, expected)

    def test_recently_restarted_stream_gets_streak_priority(self):
        alice = online("alice")
        alice.settings.watch_streak = True
        alice.stream.minute_watched = 10
        with patch.object(Streamer, "toggle_chat"), patch.object(
            Streamer, "__str__", lambda self: self.username
        ):
            alice.set_offline()
            alice.set_online()
        alice.online_at -= 31
        self.assertEqual(alice.stream.minute_watched, 0)
        self.assertEqual(
            self.run_iteration([alice], [Priority.STREAK]),
            {"alice": (alice, STREAK)},
        )

    def test_confirmed_streak_releases_priority_before_cutoff(self):
        alice = online("alice")
        alice.settings.watch_streak = True
        alice.update_history("WATCH_STREAK", 450)
        self.assertEqual(self.run_iteration([alice], [Priority.STREAK]), {})

    def test_new_streak_waits_for_current_streaks_to_finish(self):
        alice, bob, carol = online("alice"), online("bob"), online("carol")
        for streamer in (alice, bob, carol):
            streamer.settings.watch_streak = True
        alice.is_online = False
        twitch = Twitch.__new__(Twitch)
        twitch.running = True
        twitch.user_agent = "test"
        targets = []

        def report_targets(previous, current):
            targets.append(current)
            if len(targets) == 1:
                alice.is_online = True
            elif len(targets) == 2:
                bob.update_history("WATCH_STREAK", 450)
            elif len(targets) == 3:
                twitch.running = False
            return current

        clock = iter(range(1000, 100000, 60))
        with patch.object(
            Twitch, "_Twitch__log_watch_targets", side_effect=report_targets
        ), patch.object(
            Twitch, "_Twitch__report_video"
        ), patch.object(
            Streamer, "__str__", lambda self: self.username
        ), patch(
            "TwitchChannelPointsMiner.classes.Twitch.requests.post",
            return_value=Mock(status_code=204),
        ), patch(
            "TwitchChannelPointsMiner.classes.Twitch.time.time",
            side_effect=lambda: next(clock),
        ):
            twitch.send_minute_watched_events(
                [alice, bob, carol], [Priority.STREAK]
            )

        self.assertEqual(list(targets[0]), ["bob", "carol"])
        self.assertEqual(list(targets[1]), ["bob", "carol"])
        self.assertEqual(list(targets[2]), ["carol", "alice"])

    def test_finished_auto_drop_channel_is_not_selected_by_other_priorities(self):
        for priority in (
            Priority.ORDER,
            Priority.SUBSCRIBED,
            Priority.STREAK,
            Priority.POINTS_ASCENDING,
            Priority.POINTS_DESCEDING,
        ):
            with self.subTest(priority=priority):
                unter = online("unter")
                unter.drops_only = True
                unter.settings.watch_streak = True
                unter.activeMultipliers = [{"factor": 2}]
                self.assertEqual(
                    self.run_iteration([unter], [Priority.DROPS, priority]), {}
                )

    def test_configured_channel_without_drops_still_earns_points(self):
        alice = online("alice")
        targets = self.run_iteration([alice], [Priority.DROPS, Priority.ORDER])
        self.assertEqual(targets, {"alice": (alice, ORDER)})

    def test_auto_drop_channel_with_open_drop_is_still_selected(self):
        from test_drops import campaign_data, drop_data

        unter = online("unter")
        unter.drops_only = True
        unter.stream.campaigns = [Campaign(campaign_data([drop_data()]))]
        targets = self.run_iteration([unter], [Priority.DROPS, Priority.ORDER])
        self.assertEqual(
            targets, {"unter": (unter, WATCH_REASONS[Priority.DROPS])}
        )

    def test_badges_take_precedence_over_game_items(self):
        from test_drops import campaign_data, drop_data

        item, badge = online("item"), online("badge")
        item.stream.campaigns = [
            Campaign(campaign_data([drop_data(distribution="DIRECT_ENTITLEMENT")]))
        ]
        badge.stream.campaigns = [Campaign(campaign_data([drop_data()]))]
        self.assertEqual(
            self.run_iteration([item, badge], [Priority.DROPS]),
            {"badge": (badge, WATCH_REASONS[Priority.DROPS])},
        )
        badge.stream.campaigns[0].drops[0].is_claimed = True
        self.assertEqual(
            self.run_iteration([item, badge], [Priority.DROPS]),
            {"item": (item, WATCH_REASONS[Priority.DROPS])},
        )
        badge.stream.campaigns[0].drops[0].is_claimed = False
        self.assertEqual(
            self.run_iteration([item, badge], [Priority.DROPS]),
            {"badge": (badge, WATCH_REASONS[Priority.DROPS])},
        )

    def test_badge_priority_preserves_order_between_badges(self):
        from test_drops import campaign_data, drop_data

        first, second = online("first"), online("second")
        for streamer in (first, second):
            streamer.stream.campaigns = [Campaign(campaign_data([drop_data()]))]
        self.assertEqual(
            self.run_iteration([first, second], [Priority.DROPS]),
            {"first": (first, WATCH_REASONS[Priority.DROPS])},
        )

    def test_external_badge_precedes_followed_game_item(self):
        from test_drops import campaign_data, drop_data

        own, external = online("own"), online("external")
        own.stream.campaigns = [
            Campaign(campaign_data([drop_data(distribution="IN_GAME")]))
        ]
        external.stream.campaigns = [Campaign(campaign_data([drop_data()]))]
        external.drops_only = True
        self.assertEqual(
            self.run_iteration([external, own], [Priority.DROPS]),
            {"external": (external, WATCH_REASONS[Priority.DROPS])},
        )

    def test_followed_badge_precedes_external_badge(self):
        from test_drops import campaign_data, drop_data

        own, external = online("own"), online("external")
        own.stream.campaigns = [Campaign(campaign_data([drop_data()]))]
        external.stream.campaigns = [Campaign(campaign_data([drop_data()]))]
        external.drops_only = True
        self.assertEqual(
            self.run_iteration([external, own], [Priority.DROPS]),
            {"own": (own, WATCH_REASONS[Priority.DROPS])},
        )

    def test_drop_slot_prefers_a_channel_that_also_needs_a_streak(self):
        from test_drops import campaign_data, drop_data

        drop_only, streak_drop, streak_only = (
            online("drop_only"),
            online("streak_drop"),
            online("streak_only"),
        )
        for streamer in (drop_only, streak_drop):
            streamer.stream.campaigns = [Campaign(campaign_data([drop_data()]))]
        for streamer in (drop_only, streak_drop, streak_only):
            streamer.settings.watch_streak = True
        # The plain drop channel already earned its streak on this stream.
        drop_only.stream.watch_streak_missing = False
        self.assertEqual(
            self.run_iteration(
                [drop_only, streak_drop, streak_only],
                [Priority.DROPS, Priority.STREAK],
                response=[Mock(status_code=204), Mock(status_code=204)],
            ),
            {
                "streak_drop": (streak_drop, WATCH_REASONS[Priority.DROPS]),
                "streak_only": (streak_only, WATCH_REASONS[Priority.STREAK]),
            },
        )

    def test_deselected_channel_does_not_count_gap(self):
        alice, bob = online("alice"), online("bob")
        alice.settings.watch_streak = False
        bob.settings.watch_streak = True
        with patch(
            "TwitchChannelPointsMiner.classes.entities.Stream.time.monotonic",
            side_effect=[0, 60, 660, 720],
        ), patch.object(Stream, "start_watch_monitor"), patch.object(
            Stream, "watch_retry_due", return_value=None
        ):
            alice.stream.update_minute_watched()
            alice.stream.update_minute_watched()
            observed = []

            def resume():
                alice.stream.update_minute_watched()
                observed.append(alice.stream.minute_watched)

            self.run_iteration(
                [alice, bob], [Priority.STREAK], after_request=resume
            )
            self.assertEqual(observed, [1])

    def test_failed_requests_do_not_count_gap(self):
        for response in (
            Mock(status_code=500),
            requests.exceptions.ConnectionError("test"),
            requests.exceptions.Timeout("test"),
        ):
            with self.subTest(response=response):
                alice = online("alice")
                with patch(
                    "TwitchChannelPointsMiner.classes.entities.Stream.time.monotonic",
                    side_effect=[0, 60, 660],
                ), patch.object(Stream, "start_watch_monitor"), patch.object(
                    Stream, "watch_retry_due", return_value=None
                ):
                    alice.stream.update_minute_watched()
                    alice.stream.update_minute_watched()
                    observed = []

                    def resume():
                        alice.stream.update_minute_watched()
                        observed.append(alice.stream.minute_watched)

                    self.run_iteration(
                        [alice], [Priority.ORDER], response, after_request=resume
                    )
                    self.assertEqual(observed, [1])

    def test_missing_watch_confirmation_reloads_playback_at_most_twice(self):
        alice = online("alice")
        twitch = Twitch.__new__(Twitch)
        twitch.running = True
        twitch.user_agent = "test"
        clock = [0]
        reloads = []

        def load_video(streamer, cache):
            if streamer.username not in cache:
                reloads.append(clock[0])
                cache[streamer.username] = ("playlist", clock[0])
            return True

        def sleep(seconds, chunk_size):
            clock[0] += seconds
            if clock[0] >= 1200:
                twitch.running = False

        with patch.object(Twitch, "load_stream_segment", side_effect=load_video), \
             patch.object(Twitch, "_Twitch__chuncked_sleep", side_effect=sleep), \
             patch.object(Streamer, "__str__", lambda self: self.username), \
             patch("TwitchChannelPointsMiner.classes.Twitch.requests.post",
                   return_value=Mock(status_code=204)), \
             patch("time.time", side_effect=lambda: clock[0]), \
             patch("time.monotonic", side_effect=lambda: clock[0]), \
             self.assertLogs("TwitchChannelPointsMiner.classes.Twitch", "WARNING") as logs:
            twitch.send_minute_watched_events([alice], [Priority.ORDER])

        self.assertEqual(reloads, [0, 360, 720])
        self.assertIn("retry 1/2", logs.output[0])
        self.assertIn("retry 2/2", logs.output[1])
        self.assertIn("no further retries", logs.output[1])


class RecheckOfflineStreamersTests(unittest.TestCase):
    def recheck(self, streamers, broadcast_ids):
        twitch = Twitch.__new__(Twitch)
        twitch.running = True
        with patch.object(
            Twitch, "get_broadcast_id", side_effect=broadcast_ids
        ) as get_id, patch.object(
            Twitch, "check_streamer_online"
        ) as check, patch(
            "TwitchChannelPointsMiner.classes.Twitch.time.sleep"
        ):
            twitch.recheck_offline_streamers(streamers)
        return get_id, check

    def offline(self, name):
        streamer = Streamer(name, settings=StreamerSettings())
        streamer.channel_id = name
        return streamer

    def test_missed_live_notification_is_picked_up(self):
        alice, bob = self.offline("alice"), self.offline("bob")
        _, check = self.recheck([alice, bob], [StreamerIsOfflineException, "123"])
        check.assert_called_once_with(bob)

    def test_skips_online_drop_only_and_recently_offline(self):
        on, drops, recent = online("on"), self.offline("drops"), self.offline("recent")
        drops.drops_only = True
        recent.offline_at = time.time()
        get_id, check = self.recheck([on, drops, recent], ["123"] * 3)
        get_id.assert_not_called()
        check.assert_not_called()

    def test_failed_lookup_does_not_stop_the_check(self):
        alice, bob = self.offline("alice"), self.offline("bob")
        _, check = self.recheck([alice, bob], [KeyError("data"), "123"])
        check.assert_called_once_with(bob)


if __name__ == "__main__":
    unittest.main()
