from django.test import TestCase, Client
from django.urls import reverse
import datetime
import os
from .models import RunActivity, ARace, TrainingBlock, BRace

class RunActivityModelTests(TestCase):
    def test_elevation_gain_field_can_be_saved(self):
        run = RunActivity.objects.create(
            activity_id="test_elevation_123",
            date=datetime.date.today(),
            distance_km=10.0,
            duration_minutes=60.0,
            elevation_gain=150.5
        )
        run.refresh_from_db()
        self.assertEqual(run.elevation_gain, 150.5)

class DashboardViewTests(TestCase):
    def test_dashboard_view_includes_elevation_data(self):
        RunActivity.objects.create(
            activity_id="test_view_1",
            date=datetime.date.today(),
            distance_km=10.0,
            duration_minutes=60.0,
            elevation_gain=150.5
        )
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('weekly_elevation', response.context)

        weekly_elevation_json = response.context['weekly_elevation']
        self.assertIn('150.5', weekly_elevation_json)

from unittest.mock import patch, MagicMock
from .tasks import sync_garmin_data

class TriggerSyncViewTests(TestCase):
    @patch('dashboard.views.async_task')
    def test_trigger_sync_view(self, mock_async_task):
        mock_async_task.return_value = 'mock-task-123'

        response = self.client.get('/trigger-sync/')

        self.assertEqual(response.status_code, 200)
        mock_async_task.assert_called_once_with(sync_garmin_data)

        self.assertIn('hx-get="/sync-status/mock-task-123/"', response.content.decode())
        self.assertIn('Syncing with Garmin', response.content.decode())

class SyncTaskTests(TestCase):
    @patch('dashboard.tasks.glob.glob')
    @patch('dashboard.tasks.subprocess.run')
    @patch('dashboard.tasks.sqlite3.connect')
    def test_sync_garmin_data_imports_elevation_gain(self, mock_connect, mock_subprocess, mock_glob):
        # Mock environment variables
        with patch.dict('os.environ', {'GARMIN_USERNAME': 'test', 'GARMIN_PASSWORD': 'test'}):
            # Setup mock SQLite connection
            mock_conn = MagicMock()
            mock_cursor = MagicMock()
            mock_connect.return_value = mock_conn
            mock_conn.cursor.return_value = mock_cursor

            # Setup mock data return
            # Columns: activity_id, start_time, distance, elapsed_time, tss, ascent
            import datetime
            # Date needs to be within last 2 years for sync task to import it
            recent_date = datetime.datetime.now() - datetime.timedelta(days=10)
            mock_row = {
                'activity_id': '12345',
                'start_time': recent_date.strftime('%Y-%m-%d %H:%M:%S'),
                'distance': 5.0,
                'elapsed_time': '00:30:00',
                'moving_time': '00:30:00',
                'avg_speed': 10.0,
                'avg_hr': 150,
                'ascent': 120.5
            }
            mock_cursor.fetchall.return_value = [mock_row]
            # Return a fake FIT file so the import path proceeds instead of hitting S1 guard
            mock_glob.return_value = ['/fake/path/activities/12345.fit']

            # Mock os.path.exists selectively for db file
            orig_exists = os.path.exists
            def side_effect(path):
                if 'garmin.db' in str(path):
                    return True
                return orig_exists(path)
            with patch('os.path.exists', side_effect=side_effect):
                sync_garmin_data()

            # Verify data was imported
            run = RunActivity.objects.get(activity_id='12345')
            self.assertEqual(run.elevation_gain, 120.5)

    @patch('builtins.print')
    @patch('dashboard.tasks.os.makedirs')
    def test_sync_garmin_data_missing_credentials(self, mock_makedirs, mock_print):
        with patch.dict('os.environ', {'GARMIN_USERNAME': '', 'GARMIN_PASSWORD': ''}):
            sync_garmin_data()

            mock_print.assert_any_call("Garmin credentials missing in .env")
            mock_makedirs.assert_not_called()
    @patch('dashboard.tasks.subprocess.run')
    def test_sync_garmin_data_handles_subprocess_error(self, mock_subprocess):
        import subprocess
        # Setup mock to raise CalledProcessError
        mock_subprocess.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=['garmindb_cli.py']
        )

        with patch.dict('os.environ', {'GARMIN_USERNAME': 'test', 'GARMIN_PASSWORD': 'test'}):
            # This should catch the exception and return gracefully without crashing
            sync_garmin_data()

            # Verify the mock was actually called
            mock_subprocess.assert_called_once()

    @patch('dashboard.tasks.RunActivity.objects')
    @patch('dashboard.tasks.glob.glob')
    @patch('dashboard.tasks.subprocess.run')
    def test_sync_garmin_data_s1_guard_fails_on_stale_auth(self, mock_subprocess, mock_glob, mock_runactivity_objects):
        """
        S1 guard: when 0 FIT files downloaded AND newest RunActivity is > 7 days old,
        the task must write a 'failed' lock status (not success) — simulating the
        6-week freeze caused by stale GarminDB OAuth token + stray .json files.
        """
        import subprocess

        # subprocess.run succeeds (download ran) but glob finds no new .fit files
        mock_subprocess.return_value = MagicMock()
        mock_glob.return_value = []

        # Mock the newest RunActivity to be > 7 days old (stale DB)
        mock_old_activity = MagicMock()
        mock_old_activity.date = (datetime.date.today() - datetime.timedelta(days=10))
        mock_runactivity_objects.order_by.return_value.first.return_value = mock_old_activity

        with patch.dict('os.environ', {'GARMIN_USERNAME': 'test', 'GARMIN_PASSWORD': 'test'}):
            with patch('dashboard.tasks._write_lock_status') as mock_write_lock:
                sync_garmin_data()

                # Must write failed status, not success
                mock_write_lock.assert_called_once()
                call_args = mock_write_lock.call_args[0][0]
                self.assertEqual(call_args['status'], 'failed')
                self.assertIn('auth likely expired', call_args['error'])


# -------------------------------------------------------------------
# Part B — link_runs_to_block
# -------------------------------------------------------------------
from .signals import link_runs_to_block


class LinkRunsToBlockTests(TestCase):
    def setUp(self):
        # Create an A Race and Training Block
        self.race = ARace.objects.create(
            name="London Marathon 2026",
            date=datetime.date(2026, 4, 26),
        )
        self.block = TrainingBlock.objects.create(
            a_race=self.race,
            name="London Marathon Block",
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )

    def test_run_inside_block_date_range_gets_linked(self):
        """Run inside block date range, currently unlinked → gets linked to that block."""
        run = RunActivity.objects.create(
            activity_id="run_inside_block",
            date=datetime.date(2026, 2, 15),
            distance_km=10.0,
            duration_minutes=60.0,
        )
        self.assertIsNone(run.training_block)

        linked = link_runs_to_block(self.block)

        run.refresh_from_db()
        self.assertEqual(run.training_block, self.block)
        self.assertEqual(linked, 1)

    def test_run_already_correctly_linked_is_idempotent(self):
        """Run already correctly linked → idempotent (run.training_block unchanged)."""
        other_race = ARace.objects.create(
            name="Other Race",
            date=datetime.date(2026, 6, 1),
        )
        other_block = TrainingBlock.objects.create(
            a_race=other_race,
            name="Other Block",
            start_date=datetime.date(2026, 3, 1),
            end_date=datetime.date(2026, 6, 1),
        )
        run = RunActivity.objects.create(
            activity_id="run_already_linked",
            date=datetime.date(2026, 2, 15),
            distance_km=10.0,
            duration_minutes=60.0,
            training_block=self.block,  # already linked correctly
        )

        linked = link_runs_to_block(self.block)

        run.refresh_from_db()
        self.assertEqual(run.training_block, self.block)
        self.assertEqual(linked, 0)

    def test_run_overlapping_blocks_latest_end_date_wins(self):
        """Run inside date range, but a different block with later end_date also covers it
        → run relinked to the 'latest end_date wins' block."""
        # block ends 2026-04-26; later_block ends 2026-06-01
        later_race = ARace.objects.create(
            name="June Race 2026",
            date=datetime.date(2026, 6, 1),
        )
        later_block = TrainingBlock.objects.create(
            a_race=later_race,
            name="June Block",
            start_date=datetime.date(2026, 3, 1),
            end_date=datetime.date(2026, 6, 1),
        )
        run = RunActivity.objects.create(
            activity_id="run_overlap",
            date=datetime.date(2026, 3, 15),
            distance_km=10.0,
            duration_minutes=60.0,
            training_block=self.block,  # currently linked to earlier block
        )

        # link_runs_to_block on the later block should win
        linked = link_runs_to_block(later_block)

        run.refresh_from_db()
        self.assertEqual(run.training_block, later_block)
        self.assertEqual(linked, 1)

    def test_run_outside_block_date_range_ignored(self):
        """Run outside block date range → ignored (training_block stays None)."""
        run = RunActivity.objects.create(
            activity_id="run_outside",
            date=datetime.date(2025, 12, 1),
            distance_km=10.0,
            duration_minutes=60.0,
        )
        self.assertIsNone(run.training_block)

        linked = link_runs_to_block(self.block)

        run.refresh_from_db()
        self.assertIsNone(run.training_block)
        self.assertEqual(linked, 0)

    def test_dry_run_does_not_save(self):
        """dry_run=True → nothing saved (run.training_block unchanged)."""
        run = RunActivity.objects.create(
            activity_id="run_dry",
            date=datetime.date(2026, 2, 15),
            distance_km=10.0,
            duration_minutes=60.0,
        )
        self.assertIsNone(run.training_block)

        linked = link_runs_to_block(self.block, dry_run=True)

        run.refresh_from_db()
        self.assertIsNone(run.training_block)
        self.assertEqual(linked, 1)

    def test_block_with_zero_overlapping_runs_returns_zero(self):
        """Block with zero overlapping runs → returns 0, no errors."""
        # A block that covers no runs
        other_race = ARace.objects.create(
            name="Future Race",
            date=datetime.date(2027, 4, 26),
        )
        empty_block = TrainingBlock.objects.create(
            a_race=other_race,
            name="Future Block",
            start_date=datetime.date(2027, 1, 5),
            end_date=datetime.date(2027, 4, 26),
        )

        linked = link_runs_to_block(empty_block)

        self.assertEqual(linked, 0)

    def test_shrinking_block_unlinks_runs_now_outside_range(self):
        """Block dates narrow so a previously-linked run is now outside → unlinked."""
        from django.db.models.signals import post_save
        from dashboard.signals import training_block_saved

        # Run on Feb 15, originally inside the Jan 5 – Apr 26 block.
        run = RunActivity.objects.create(
            activity_id="run_shrink_test",
            date=datetime.date(2026, 2, 15),
            distance_km=10.0,
            duration_minutes=60.0,
            training_block=self.block,
        )
        self.assertEqual(run.training_block, self.block)

        # Shrink block to end on Jan 31 — Feb 15 is now outside.
        # Disconnect post_save so we test link_runs_to_block in isolation.
        post_save.disconnect(training_block_saved, sender=TrainingBlock)
        try:
            self.block.end_date = datetime.date(2026, 1, 31)
            self.block.save()
            link_runs_to_block(self.block)
        finally:
            post_save.connect(training_block_saved, sender=TrainingBlock)

        run.refresh_from_db()
        self.assertIsNone(run.training_block)

    def test_expanding_block_links_runs_now_inside_range_no_double_link(self):
        """Block dates widen to cover a previously-unlinked run → linked; second call is idempotent."""
        from django.db.models.signals import post_save
        from dashboard.signals import training_block_saved

        # Run on May 15, originally outside the Jan 5 – Apr 26 block.
        run = RunActivity.objects.create(
            activity_id="run_expand_test",
            date=datetime.date(2026, 5, 15),
            distance_km=10.0,
            duration_minutes=60.0,
        )
        self.assertIsNone(run.training_block)

        # Widen block to cover May. Disconnect post_save so the explicit
        # link_runs_to_block call below is the one that does the linking —
        # otherwise the signal would link the run on save and the explicit
        # call would just be a no-op (idempotent), which isn't what we want
        # to test here.
        post_save.disconnect(training_block_saved, sender=TrainingBlock)
        try:
            self.block.end_date = datetime.date(2026, 5, 31)
            self.block.save()
            linked1 = link_runs_to_block(self.block)
        finally:
            post_save.connect(training_block_saved, sender=TrainingBlock)
        self.assertEqual(linked1, 1)
        run.refresh_from_db()
        self.assertEqual(run.training_block, self.block)

        # Calling again should be idempotent — no error, no double-save.
        linked2 = link_runs_to_block(self.block)
        self.assertEqual(linked2, 0)
        run.refresh_from_db()
        self.assertEqual(run.training_block, self.block)


# -------------------------------------------------------------------
# Part B.5 — _link_new_runs_to_blocks (post-import auto-link hook)
# -------------------------------------------------------------------
from .tasks import _link_new_runs_to_blocks


class LinkNewRunsToBlocksTests(TestCase):
    """Tests for the finalize_garmin_import → _link_new_runs_to_blocks hook.

    Covers the bug fix where new RunActivity rows from the Garmin sync
    pipeline (created via bulk_create, which bypasses signals) used to
    stay orphaned with training_block=NULL until manual intervention.
    """

    def setUp(self):
        self.race = ARace.objects.create(
            name="London Marathon 2026",
            date=datetime.date(2026, 4, 26),
        )
        self.block = TrainingBlock.objects.create(
            a_race=self.race,
            name="London Marathon Block",
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )

    def test_linker_attaches_orphaned_runs_to_matching_block(self):
        """Run created via bulk_create (signal-bypassed) with NULL block
        → linker attaches it to the block whose date range covers it."""
        # Simulate the bulk_create path: create runs with training_block unset.
        RunActivity.objects.bulk_create([
            RunActivity(
                activity_id="orphan_run_1",
                date=datetime.date(2026, 2, 15),
                distance_km=10.0,
                duration_minutes=60.0,
            ),
            RunActivity(
                activity_id="orphan_run_2",
                date=datetime.date(2026, 3, 20),
                distance_km=15.0,
                duration_minutes=75.0,
            ),
        ])
        # Confirm they're orphaned (sanity check on the test setup).
        for run in RunActivity.objects.all():
            self.assertIsNone(run.training_block)

        linked = _link_new_runs_to_blocks()

        self.assertEqual(linked, 2)
        runs = RunActivity.objects.order_by("activity_id")
        self.assertEqual(runs[0].training_block, self.block)
        self.assertEqual(runs[1].training_block, self.block)

    def test_linker_is_idempotent_across_calls(self):
        """Calling twice doesn't error, doesn't change state, returns 0 second time."""
        RunActivity.objects.create(
            activity_id="idempotent_run",
            date=datetime.date(2026, 2, 15),
            distance_km=10.0,
            duration_minutes=60.0,
        )

        first = _link_new_runs_to_blocks()
        second = _link_new_runs_to_blocks()

        self.assertEqual(first, 1)
        self.assertEqual(second, 0)
        run = RunActivity.objects.get(activity_id="idempotent_run")
        self.assertEqual(run.training_block, self.block)

    def test_linker_handles_zero_blocks_and_zero_runs(self):
        """No blocks + no runs → returns 0 with no errors."""
        TrainingBlock.objects.all().delete()
        RunActivity.objects.all().delete()
        linked = _link_new_runs_to_blocks()
        self.assertEqual(linked, 0)

    def test_linker_skips_runs_outside_all_block_date_ranges(self):
        """Run outside every block's range → stays unlinked, counted as 0."""
        RunActivity.objects.create(
            activity_id="outside_run",
            date=datetime.date(2025, 12, 1),  # before block starts
            distance_km=10.0,
            duration_minutes=60.0,
        )

        linked = _link_new_runs_to_blocks()

        self.assertEqual(linked, 0)
        run = RunActivity.objects.get(activity_id="outside_run")
        self.assertIsNone(run.training_block)


# -------------------------------------------------------------------
# Part C — block_create view
# -------------------------------------------------------------------
class BlockCreateViewTests(TestCase):
    def test_post_with_all_required_fields_creates_race_and_block(self):
        """POST with all required fields filled → creates A Race + Training Block,
        redirects to block_detail."""
        race_date = datetime.date(2026, 4, 26)
        block_start = datetime.date(2026, 1, 5)
        response = self.client.post(
            reverse('block_create'),
            {
                'race-name': 'London Marathon 2026',
                'race-date': race_date.isoformat(),
                'race-goal_time': '',
                'race-feeling': '',
                'race-notes': '',
                'block-name': 'London Block',
                'block-start_date': block_start.isoformat(),
                'block-end_date': race_date.isoformat(),
            }
        )

        self.assertEqual(ARace.objects.count(), 1)
        self.assertEqual(TrainingBlock.objects.count(), 1)
        race = ARace.objects.first()
        block = TrainingBlock.objects.first()
        self.assertEqual(block.a_race, race)
        self.assertRedirects(response, reverse('block_detail', args=[block.id]))

    def test_post_with_blank_fields_auto_fills(self):
        """POST with blank name, start_date, end_date → auto-fills correctly
        (name = '{race_name} Block', start = race - 16 weeks, end = race day)."""
        race_date = datetime.date(2026, 4, 26)
        response = self.client.post(
            reverse('block_create'),
            {
                'race-name': 'Boston Marathon 2026',
                'race-date': race_date.isoformat(),
                'race-goal_time': '',
                'race-feeling': '',
                'race-notes': '',
                'block-name': '',
                'block-start_date': '',
                'block-end_date': '',
            }
        )

        block = TrainingBlock.objects.first()
        race = block.a_race
        self.assertEqual(block.name, 'Boston Marathon 2026 Block')
        self.assertEqual(block.start_date, race_date - datetime.timedelta(weeks=16))
        self.assertEqual(block.end_date, race_date)
        self.assertRedirects(response, reverse('block_detail', args=[block.id]))

    def test_post_with_invalid_data_returns_form_errors(self):
        """POST with invalid data → returns 200 with form errors, no records created."""
        response = self.client.post(
            reverse('block_create'),
            {
                'race-name': '',
                'race-date': 'not-a-date',
                'race-goal_time': '',
                'race-feeling': '',
                'race-notes': '',
                'block-name': '',
                'block-start_date': '',
                'block-end_date': '',
            }
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'error')
        self.assertEqual(ARace.objects.count(), 0)
        self.assertEqual(TrainingBlock.objects.count(), 0)

    def test_post_end_date_before_start_date_returns_form_error(self):
        """end_date < start_date → form-level error from TrainingBlockForm.clean(), no save."""
        race_date = datetime.date(2026, 4, 26)
        response = self.client.post(
            reverse('block_create'),
            {
                'race-name': 'London Marathon 2026',
                'race-date': race_date.isoformat(),
                'race-goal_time': '',
                'race-feeling': '',
                'race-notes': '',
                'block-name': 'Bad Block',
                'block-start_date': race_date.isoformat(),  # start = race day
                'block-end_date': (race_date - datetime.timedelta(weeks=1)).isoformat(),  # end < start
            }
        )

        self.assertEqual(response.status_code, 200)
        # TrainingBlockForm.clean raises ValidationError that appears in form errors
        self.assertFalse(TrainingBlock.objects.exists())

    def test_post_creates_three_sections_with_correct_date_ranges(self):
        """block_create POST → creates Base, Race Specific, and Taper sections
        with the correct date ranges (Base=4w from block start, Taper=2w from race day)."""
        race_date = datetime.date(2026, 4, 26)
        block_start = datetime.date(2026, 1, 5)  # 15 weeks before race
        response = self.client.post(
            reverse('block_create'),
            {
                'race-name': 'London Marathon 2026',
                'race-date': race_date.isoformat(),
                'race-goal_time': '',
                'race-feeling': '',
                'race-notes': '',
                'block-name': 'London Block',
                'block-start_date': block_start.isoformat(),
                'block-end_date': race_date.isoformat(),
            }
        )

        self.assertRedirects(response, reverse('block_detail', args=[TrainingBlock.objects.first().id]))

        block = TrainingBlock.objects.prefetch_related('sections').first()
        sections = list(block.sections.all().order_by('order'))
        self.assertEqual(len(sections), 3)

        # Base: first 4 weeks of the block
        base = sections[0]
        self.assertEqual(base.name, 'Base')
        self.assertEqual(base.order, 0)
        self.assertEqual(base.start_date, block_start)
        self.assertEqual(base.end_date, block_start + datetime.timedelta(weeks=4) - datetime.timedelta(days=1))

        # Taper: last 2 weeks, ending on race day
        taper = sections[2]
        self.assertEqual(taper.name, 'Taper')
        self.assertEqual(taper.order, 2)
        self.assertEqual(taper.start_date, race_date - datetime.timedelta(weeks=2))
        self.assertEqual(taper.end_date, race_date)

        # Race Specific: gap between Base and Taper
        race_specific = sections[1]
        self.assertEqual(race_specific.name, 'Race Specific')
        self.assertEqual(race_specific.order, 1)
        self.assertEqual(race_specific.start_date, base.end_date + datetime.timedelta(days=1))
        self.assertEqual(race_specific.end_date, taper.start_date - datetime.timedelta(days=1))


# -------------------------------------------------------------------
# Part D — block_detail_edit view
# -------------------------------------------------------------------

class BlockDetailEditViewTests(TestCase):
    def setUp(self):
        from .models import ARace, TrainingBlock
        self.a_race = ARace.objects.create(
            name='Edinburgh Marathon 2026',
            date=datetime.date(2026, 6, 14),
            goal_time='4:00:00',
            feeling='Good',
            notes='Flat course',
        )
        self.block = TrainingBlock.objects.create(
            a_race=self.a_race,
            name='Edinburgh Block',
            start_date=datetime.date(2026, 2, 16),
            end_date=datetime.date(2026, 6, 14),
        )

    def test_block_details_edit_get_returns_200(self):
        """GET /blocks/<id>/edit/details/ → 200 with pre-populated form."""
        response = self.client.get(
            reverse('block_detail_edit', args=[self.block.id])
        )
        self.assertEqual(response.status_code, 200)
        # Race name pre-populated
        self.assertContains(response, 'Edinburgh Marathon 2026')
        # Block name pre-populated
        self.assertContains(response, 'Edinburgh Block')

    def test_block_details_edit_not_found(self):
        """GET with nonexistent pk → 404."""
        response = self.client.get(
            reverse('block_detail_edit', args=[99999])
        )
        self.assertEqual(response.status_code, 404)

    def test_block_details_edit_success(self):
        """POST valid data → block + a_race updated, redirects to block_detail."""
        response = self.client.post(
            reverse('block_detail_edit', args=[self.block.id]),
            {
                'a_race_name': 'Edinburgh Marathon 2026 (Updated)',
                'a_race_date': '2026-06-20',
                'a_race_goal_time': '3:55:00',
                'a_race_feeling': 'Great',
                'a_race_notes': 'Updated notes',
                'name': 'Edinburgh Updated Block',
                'start_date': '2026-02-16',
                'end_date': '2026-06-20',
            }
        )
        self.assertRedirects(response, reverse('block_detail', args=[self.block.id]))

        self.block.refresh_from_db()
        self.a_race.refresh_from_db()
        self.assertEqual(self.block.name, 'Edinburgh Updated Block')
        self.assertEqual(self.block.end_date, datetime.date(2026, 6, 20))
        self.assertEqual(self.a_race.name, 'Edinburgh Marathon 2026 (Updated)')
        self.assertEqual(self.a_race.goal_time, '3:55:00')
        self.assertEqual(self.a_race.feeling, 'Great')
        self.assertEqual(self.a_race.notes, 'Updated notes')

    def test_block_details_edit_a_race_date_syncs_end_date(self):
        """Changing A race date updates block end_date to match (auto-sync)."""
        self.client.post(
            reverse('block_detail_edit', args=[self.block.id]),
            {
                'a_race_name': 'Edinburgh Marathon 2026',
                'a_race_date': '2026-07-01',
                'a_race_goal_time': '',
                'a_race_feeling': '',
                'a_race_notes': '',
                'name': 'Edinburgh Block',
                'start_date': '2026-02-16',
                'end_date': '2026-06-14',  # deliberately different — should be overwritten
            }
        )
        self.block.refresh_from_db()
        self.a_race.refresh_from_db()
        self.assertEqual(self.a_race.date, datetime.date(2026, 7, 1))
        # end_date auto-synced to a_race.date
        self.assertEqual(self.block.end_date, datetime.date(2026, 7, 1))

    def test_block_details_edit_rejects_end_before_start(self):
        """end_date < start_date → form error, no save."""
        response = self.client.post(
            reverse('block_detail_edit', args=[self.block.id]),
            {
                'a_race_name': 'Edinburgh Marathon 2026',
                'a_race_date': '2026-06-14',
                'a_race_goal_time': '',
                'a_race_feeling': '',
                'a_race_notes': '',
                'name': 'Edinburgh Block',
                'start_date': '2026-06-14',  # race day
                'end_date': '2026-02-16',   # before start — invalid
            }
        )
        self.assertEqual(response.status_code, 200)
        self.block.refresh_from_db()
        self.assertEqual(self.block.start_date, datetime.date(2026, 2, 16))
        self.assertEqual(self.block.end_date, datetime.date(2026, 6, 14))


# -------------------------------------------------------------------
# Part D — TrainingBlockForm.clean
# -------------------------------------------------------------------
from .forms import TrainingBlockForm


class TrainingBlockFormTests(TestCase):
    def test_end_date_after_start_date_is_valid(self):
        """end_date >= start_date → valid."""
        form = TrainingBlockForm(data={
            'name': 'Test Block',
            'start_date': datetime.date(2026, 1, 5),
            'end_date': datetime.date(2026, 4, 26),
        })
        self.assertTrue(form.is_valid())


# -------------------------------------------------------------------
# Part E — block_section_edit view + TrainingBlockSectionForm
# -------------------------------------------------------------------

class BlockEditViewTests(TestCase):
    """Tests for the block_edit landing page redirect."""
    def setUp(self):
        self.race = ARace.objects.create(
            name='Test Race',
            date=datetime.date(2026, 6, 1),
        )
        self.block = TrainingBlock.objects.create(
            a_race=self.race,
            name='Test Block',
            start_date=datetime.date(2026, 3, 1),
            end_date=datetime.date(2026, 6, 1),
        )

    def test_block_edit_redirects_to_details(self):
        """GET /blocks/<pk>/edit/ redirects to /blocks/<pk>/edit/details/."""
        response = self.client.get(
            reverse('block_edit', args=[self.block.pk])
        )
        self.assertRedirects(
            response,
            reverse('block_detail_edit', args=[self.block.pk])
        )

    def test_block_edit_nonexistent_block_returns_404(self):
        """GET /blocks/<pk>/edit/ with nonexistent pk → 404."""
        response = self.client.get(
            reverse('block_edit', args=[99999])
        )
        self.assertEqual(response.status_code, 404)

from .forms import TrainingBlockSectionForm
from .models import TrainingBlockSection
from .views import create_sections_for_block


class BlockSectionEditViewTests(TestCase):
    """Tests for the block_section_edit view."""

    def setUp(self):
        self.race = ARace.objects.create(
            name="London Marathon 2026",
            date=datetime.date(2026, 4, 26),
        )
        self.block = TrainingBlock.objects.create(
            a_race=self.race,
            name="London Marathon Block",
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        # Pre-create three sections
        TrainingBlockSection.objects.create(
            training_block=self.block, name='Base', order=0,
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 2, 1),
        )
        TrainingBlockSection.objects.create(
            training_block=self.block, name='Race Specific', order=1,
            start_date=datetime.date(2026, 2, 2),
            end_date=datetime.date(2026, 4, 12),
        )
        TrainingBlockSection.objects.create(
            training_block=self.block, name='Taper', order=2,
            start_date=datetime.date(2026, 4, 13),
            end_date=datetime.date(2026, 4, 26),
        )
        self.url = reverse('block_section_edit', args=[self.block.pk])

    def test_section_edit_lists_existing(self):
        """GET /blocks/<pk>/edit/sections/ returns existing sections."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Base')
        self.assertContains(response, 'Race Specific')
        self.assertContains(response, 'Taper')
        self.assertContains(response, 'Add Section')

    def test_section_add(self):
        """POST action=add with valid data creates a new section."""
        # The setUp block is fully tiled, so there is no legal room for a 4th section:
        # build a block with free space at the end instead (validation rejects overlaps).
        race = ARace.objects.create(
            name="Add Test Race",
            date=datetime.date(2026, 4, 26),
        )
        block = TrainingBlock.objects.create(
            a_race=race,
            name="Add Test Block",
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        TrainingBlockSection.objects.create(
            training_block=block, name='Base', order=0,
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 1, 31),
        )
        url = reverse('block_section_edit', args=[block.pk])
        response = self.client.post(url, {
            'action': 'add',
            'name': 'Recovery Week',
            'order': 1,
            'start_date': datetime.date(2026, 2, 1),
            'end_date': datetime.date(2026, 4, 26),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(TrainingBlockSection.objects.filter(training_block=block).count(), 2)
        new_section = TrainingBlockSection.objects.get(training_block=block, order=1)
        self.assertEqual(new_section.name, 'Recovery Week')

    def test_section_update(self):
        """POST action=update modifies an existing section."""
        section = TrainingBlockSection.objects.get(training_block=self.block, order=0)
        response = self.client.post(self.url, {
            'action': 'update',
            'section_id': str(section.pk),
            'name': 'Base (Extended)',
            'order': 0,
            'start_date': datetime.date(2026, 1, 5),
            # Same end date: extending it to 8 Feb overlaps Race Specific (starts 2 Feb), which
            # validation rejects until date chaining lands — see the S3c slice.
            'end_date': datetime.date(2026, 2, 1),
        })
        section.refresh_from_db()
        self.assertEqual(section.name, 'Base (Extended)')
        self.assertEqual(
            TrainingBlockSection.objects.filter(training_block=self.block).count(), 3
        )

    def test_section_delete(self):
        """POST action=delete removes the specified section."""
        section = TrainingBlockSection.objects.get(training_block=self.block, order=1)
        response = self.client.post(self.url, {
            'action': 'delete',
            'section_id': str(section.pk),
        })
        self.assertEqual(
            TrainingBlockSection.objects.filter(training_block=self.block).count(), 2
        )
        self.assertFalse(
            TrainingBlockSection.objects.filter(pk=section.pk).exists()
        )

    def test_section_reset_to_default(self):
        """POST to the reset confirmation URL regenerates Base/RaceSpecific/Taper."""
        # Delete all existing sections first
        TrainingBlockSection.objects.filter(training_block=self.block).delete()
        self.assertEqual(TrainingBlockSection.objects.filter(training_block=self.block).count(), 0)

        # Reset via the confirmation page URL (no longer handled inline in block_section_edit)
        reset_url = reverse('block_section_reset_confirm', kwargs={'pk': self.block.pk})
        response = self.client.post(reset_url)
        self.assertEqual(response.status_code, 302)
        sections = TrainingBlockSection.objects.filter(training_block=self.block).order_by('order')
        self.assertEqual(sections.count(), 3)
        self.assertEqual(sections[0].name, 'Base')
        self.assertEqual(sections[1].name, 'Race Specific')
        self.assertEqual(sections[2].name, 'Taper')

    def test_section_reset_confirm_renders_page(self):
        """GET on the reset confirmation URL renders the confirmation page with sections listed."""
        reset_url = reverse('block_section_reset_confirm', kwargs={'pk': self.block.pk})
        response = self.client.get(reset_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'This action cannot be undone')

    def test_section_form_rejects_duplicate_order(self):
        """TrainingBlockSectionForm.clean() rejects duplicate order within the same block."""
        form = TrainingBlockSectionForm(
            data={
                'name': 'Extra Section',
                'order': 0,  # Already exists with order=0 in setUp
                'start_date': datetime.date(2026, 1, 5),
                'end_date': datetime.date(2026, 2, 1),
            },
            training_block=self.block,
        )
        self.assertFalse(form.is_valid())
        self.assertIn('order', form.errors)

    def test_edit_partial_returns_form_row(self):
        """GET ?edit=<pk> returns the inline edit row for that section (no full page)."""
        section = TrainingBlockSection.objects.get(training_block=self.block, order=0)
        response = self.client.get(self.url, {'edit': section.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'section-row-')
        self.assertNotContains(response, '<html')
        self.assertContains(response, f'value="{section.name}"')

    def test_edit_partial_scoped_to_block(self):
        """GET ?edit=<pk> for a section belonging to another block → 404."""
        other_race = ARace.objects.create(name='Other Race', date=datetime.date(2026, 9, 1))
        other_block = TrainingBlock.objects.create(
            a_race=other_race,
            name='Other Block',
            start_date=datetime.date(2026, 6, 1),
            end_date=datetime.date(2026, 9, 1),
        )
        other_section = TrainingBlockSection.objects.create(
            training_block=other_block, name='Other Section', order=0,
            start_date=datetime.date(2026, 6, 1),
            end_date=datetime.date(2026, 7, 1),
        )
        response = self.client.get(self.url, {'edit': other_section.pk})
        self.assertEqual(response.status_code, 404)

    def test_view_partial_returns_display_row(self):
        """GET ?view=<pk> returns the display row for that section (no full page, no form)."""
        section = TrainingBlockSection.objects.get(training_block=self.block, order=0)
        response = self.client.get(self.url, {'view': section.pk})
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '<html')
        self.assertContains(response, section.name)
        self.assertNotContains(response, 'value="update"')

    def test_htmx_update_returns_display_row(self):
        """HTMX POST action=update returns only the saved display row."""
        section = TrainingBlockSection.objects.get(training_block=self.block, order=0)
        response = self.client.post(self.url, {
            'action': 'update',
            'section_id': str(section.pk),
            'name': 'Renamed',
            'start_date': section.start_date,
            'end_date': section.end_date,
            'order': section.order,
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '<html')
        self.assertContains(response, 'Renamed')
        section.refresh_from_db()
        self.assertEqual(section.name, 'Renamed')

    def test_htmx_invalid_update_returns_edit_row_with_errors(self):
        """HTMX POST with end_date before start_date returns the edit row with 422."""
        section = TrainingBlockSection.objects.get(training_block=self.block, order=0)
        original_name = section.name
        response = self.client.post(self.url, {
            'action': 'update',
            'section_id': str(section.pk),
            'name': 'Renamed',
            'start_date': section.start_date,
            'end_date': datetime.date(2025, 12, 1),
            'order': section.order,
        }, HTTP_HX_REQUEST='true')
        # htmx only swaps 2xx by default, so the error row must come back 200 — the errors are in the body.
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '<html')
        self.assertContains(response, 'name="action"')
        self.assertContains(response, 'must be after start date')
        section.refresh_from_db()
        self.assertEqual(section.name, original_name)

    def test_non_htmx_update_still_redirects(self):
        """Non-HTMX POST action=update keeps the PRG redirect."""
        section = TrainingBlockSection.objects.get(training_block=self.block, order=0)
        response = self.client.post(self.url, {
            'action': 'update',
            'section_id': str(section.pk),
            'name': 'Renamed',
            'start_date': section.start_date,
            'end_date': section.end_date,
            'order': section.order,
        })
        self.assertEqual(response.status_code, 302)

    def test_htmx_delete_removes_row(self):
        """HTMX POST action=delete returns an empty body and deletes the section."""
        section = TrainingBlockSection.objects.get(training_block=self.block, order=1)
        response = self.client.post(self.url, {
            'action': 'delete',
            'section_id': str(section.pk),
        }, HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode().strip(), '')
        self.assertFalse(TrainingBlockSection.objects.filter(pk=section.pk).exists())

    def _chain_payload(self, base, end_date):
        return {
            'action': 'update',
            'section_id': str(base.pk),
            'name': base.name,
            'order': base.order,
            'start_date': base.start_date,
            'end_date': end_date,
        }

    def test_extending_end_chains_next_start(self):
        """Extending Base into Race Specific moves Race Specific's start to end + 1 day."""
        base = TrainingBlockSection.objects.get(training_block=self.block, order=0)
        race_specific = TrainingBlockSection.objects.get(training_block=self.block, order=1)
        response = self.client.post(self.url, self._chain_payload(base, datetime.date(2026, 2, 10)))
        self.assertEqual(response.status_code, 302)
        base.refresh_from_db()
        race_specific.refresh_from_db()
        self.assertEqual(base.end_date, datetime.date(2026, 2, 10))
        self.assertEqual(race_specific.start_date, datetime.date(2026, 2, 11))

    def test_shrinking_end_chains_next_earlier(self):
        """Shrinking Base lets Race Specific start earlier at end + 1 day."""
        base = TrainingBlockSection.objects.get(training_block=self.block, order=0)
        race_specific = TrainingBlockSection.objects.get(training_block=self.block, order=1)
        self.client.post(self.url, self._chain_payload(base, datetime.date(2026, 1, 20)))
        race_specific.refresh_from_db()
        self.assertEqual(race_specific.start_date, datetime.date(2026, 1, 21))

    def test_chain_rejected_when_no_room(self):
        """Extending Base to Race Specific's end date is rejected and nothing changes."""
        base = TrainingBlockSection.objects.get(training_block=self.block, order=0)
        race_specific = TrainingBlockSection.objects.get(training_block=self.block, order=1)
        response = self.client.post(
            self.url,
            self._chain_payload(base, datetime.date(2026, 4, 12)),
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'would leave no room')
        base.refresh_from_db()
        race_specific.refresh_from_db()
        self.assertEqual(base.end_date, datetime.date(2026, 2, 1))
        self.assertEqual(race_specific.start_date, datetime.date(2026, 2, 2))

    def test_htmx_chain_returns_both_rows(self):
        """HTMX chained update returns the edited row plus an OOB row for the neighbour."""
        base = TrainingBlockSection.objects.get(training_block=self.block, order=0)
        race_specific = TrainingBlockSection.objects.get(training_block=self.block, order=1)
        response = self.client.post(
            self.url,
            self._chain_payload(base, datetime.date(2026, 2, 10)),
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'section-row-{base.pk}')
        self.assertContains(response, f'section-row-{race_specific.pk}')
        self.assertContains(response, 'hx-swap-oob="true"')
        self.assertNotContains(response, '<html')
        base.refresh_from_db()
        race_specific.refresh_from_db()
        self.assertEqual(base.end_date, datetime.date(2026, 2, 10))
        self.assertEqual(race_specific.start_date, datetime.date(2026, 2, 11))

    def test_end_date_before_start_date_raises_validation_error(self):
        """end_date < start_date → raises ValidationError."""
        form = TrainingBlockForm(data={
            'name': 'Bad Block',
            'start_date': datetime.date(2026, 4, 26),
            'end_date': datetime.date(2026, 1, 5),
        })
        self.assertFalse(form.is_valid())
        self.assertIn('End date must be after start date.', form.errors['__all__'])


# -------------------------------------------------------------------
# BRaceForm tests
# -------------------------------------------------------------------
from .forms import BRaceForm


class BRaceFormTests(TestCase):
    def test_brace_form_accepts_valid_data(self):
        """Full form with valid fields saves correctly."""
        block = TrainingBlock.objects.create(
            name='Test Block',
            a_race=ARace.objects.create(name='A Race', date=datetime.date(2026, 4, 26)),
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        form = BRaceForm(
            data={
                'name': 'Hackney Half',
                'date': datetime.date(2026, 3, 15),
                'distance_km': 21.1,
                'feeling': 'Good',
                'notes': 'Felt strong.',
                'linked_run_id': '',
            },
            training_block=block,
        )
        self.assertTrue(form.is_valid(), form.errors)
        race = form.save(commit=False)
        race.training_block = block
        race.save()
        self.assertEqual(race.name, 'Hackney Half')
        self.assertEqual(race.distance_km, 21.1)
        self.assertEqual(race.training_block, block)

    def test_brace_form_rejects_date_outside_block_range(self):
        """Date < start_date or > end_date raises ValidationError."""
        block = TrainingBlock.objects.create(
            name='Test Block',
            a_race=ARace.objects.create(name='A Race', date=datetime.date(2026, 4, 26)),
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        # Date before block start
        form_early = BRaceForm(
            data={
                'name': 'Too Early',
                'date': datetime.date(2026, 1, 1),
                'distance_km': 10.0,
            },
            training_block=block,
        )
        self.assertFalse(form_early.is_valid())
        self.assertIn('date', form_early.errors)

        # Date after block end
        form_late = BRaceForm(
            data={
                'name': 'Too Late',
                'date': datetime.date(2026, 5, 1),
                'distance_km': 10.0,
            },
            training_block=block,
        )
        self.assertFalse(form_late.is_valid())
        self.assertIn('date', form_late.errors)

    def test_brace_form_rejects_distance_zero_or_negative(self):
        """clean() rejects distance_km <= 0 for past/today races."""
        block = TrainingBlock.objects.create(
            name='Test Block',
            a_race=ARace.objects.create(name='A Race', date=datetime.date(2026, 4, 26)),
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        today = datetime.date.today()
        # Use a date within the block range so clean_date doesn't block the clean() check
        within_block = max(datetime.date(2026, 1, 5), min(today, datetime.date(2026, 4, 26)))
        form = BRaceForm(
            data={
                'name': 'Bad Distance',
                'date': within_block,
                'distance_km': 0,
            },
            training_block=block,
        )
        self.assertFalse(form.is_valid())
        # clean() adds a non-field error via __all__
        self.assertTrue(form.errors['__all__'])

    def test_brace_form_accepts_optional_linked_run_id(self):
        """Hidden linked_run_id field stores value when provided."""
        block = TrainingBlock.objects.create(
            name='Test Block',
            a_race=ARace.objects.create(name='A Race', date=datetime.date(2026, 4, 26)),
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        form = BRaceForm(
            data={
                'name': 'From Run',
                'date': datetime.date(2026, 3, 15),
                'distance_km': 10.0,
                'linked_run_id': '42',
            },
            training_block=block,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['linked_run_id'], 42)


# -------------------------------------------------------------------
# brace_add view tests
# -------------------------------------------------------------------

class BraceAddViewTests(TestCase):
    def test_brace_add_get_returns_200_with_form(self):
        """GET /blocks/<block_pk>/b-races/add/ returns 200 and renders the form."""
        block = TrainingBlock.objects.create(
            name='Test Block',
            a_race=ARace.objects.create(name='A Race', date=datetime.date(2026, 4, 26)),
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        response = self.client.get(f'/blocks/{block.pk}/b-races/add/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'csrfmiddlewaretoken', count=1)
        self.assertContains(response, 'Race name')

    def test_brace_add_success_creates_b_race_and_redirects(self):
        """POST with valid data creates a B race linked to the block and redirects."""
        block = TrainingBlock.objects.create(
            name='Test Block',
            a_race=ARace.objects.create(name='A Race', date=datetime.date(2026, 4, 26)),
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        response = self.client.post(
            f'/blocks/{block.pk}/b-races/add/',
            data={
                'name': 'Hackney Half',
                'date': '2026-03-15',
                'distance_km': '21.1',
                'feeling': 'Good',
                'notes': 'Felt strong.',
                'linked_run_id': '',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, f'/blocks/{block.pk}/')
        b_race = block.b_races.get(name='Hackney Half')
        self.assertEqual(b_race.distance_km, 21.1)
        self.assertEqual(b_race.training_block, block)

    def test_brace_add_with_recent_runs_returns_runs_within_3_days(self):
        """GET ?date= returns RunActivity records within ±3 days of the date."""
        block = TrainingBlock.objects.create(
            name='Test Block',
            a_race=ARace.objects.create(name='A Race', date=datetime.date(2026, 4, 26)),
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        # Three runs: one exactly on the ref date, one 2 days before, one 4 days before
        ref_date = datetime.date(2026, 3, 10)
        run_on_ref = RunActivity.objects.create(
            activity_id='run_ref',
            date=ref_date,
            distance_km=10.0,
            duration_minutes=60.0,
        )
        run_minus2 = RunActivity.objects.create(
            activity_id='run_minus2',
            date=ref_date - datetime.timedelta(days=2),
            distance_km=5.0,
            duration_minutes=30.0,
        )
        run_minus4 = RunActivity.objects.create(
            activity_id='run_minus4',
            date=ref_date - datetime.timedelta(days=4),
            distance_km=8.0,
            duration_minutes=45.0,
        )
        response = self.client.get(f'/blocks/{block.pk}/b-races/add/?date=2026-03-10')
        self.assertEqual(response.status_code, 200)
        # ±3 days means ref_date-3 to ref_date+3 — run_minus4 is outside
        self.assertContains(response, 'run_ref')
        self.assertContains(response, 'run_minus2')
        self.assertNotContains(response, 'run_minus4')

# -------------------------------------------------------------------
# brace_edit view tests
# -------------------------------------------------------------------
class BraceEditViewTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.a_race = ARace.objects.create(name='A Race', date=datetime.date(2026, 4, 26))
        self.block = TrainingBlock.objects.create(
            name='Test Block',
            a_race=self.a_race,
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        self.brace = BRace.objects.create(
            training_block=self.block,
            name='Hackney Half',
            date=datetime.date(2026, 3, 15),
            distance_km=21.1,
            feeling='Good',
            notes='Felt strong.',
        )

    def test_brace_edit_get_returns_200_with_prepopulated_form(self):
        """GET brace_edit returns 200 and form pre-populated with existing B race."""
        response = self.client.get(
            reverse('brace_edit', kwargs={'block_pk': self.block.pk, 'pk': self.brace.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Hackney Half')
        self.assertContains(response, '21.1')
        self.assertContains(response, 'Good')
        self.assertContains(response, 'Felt strong.')

    def test_brace_edit_success_updates_brace_and_redirects(self):
        """POST with valid data updates B race and redirects to block_detail."""
        response = self.client.post(
            reverse('brace_edit', kwargs={'block_pk': self.block.pk, 'pk': self.brace.pk}),
            data={
                'name': 'Updated Race',
                'date': datetime.date(2026, 3, 20).isoformat(),
                'distance_km': '42.2',
                'feeling': 'Tired but happy',
                'notes': 'Paced well.',
                'linked_run_id': '',
            }
        )
        self.assertRedirects(
            response,
            reverse('block_detail', kwargs={'block_id': self.block.pk})
        )
        self.brace.refresh_from_db()
        self.assertEqual(self.brace.name, 'Updated Race')
        self.assertEqual(self.brace.distance_km, 42.2)

# Part B.6 — brace_delete view
# -------------------------------------------------------------------


class BraceDeleteViewTests(TestCase):
    """Tests for the brace_delete view (GET = confirmation, POST = delete)."""

    def setUp(self):
        self.race = ARace.objects.create(
            name="London Marathon 2026",
            date=datetime.date(2026, 4, 26),
        )
        self.block = TrainingBlock.objects.create(
            a_race=self.race,
            name="London Marathon Block",
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        self.b_race = BRace.objects.create(
            name="Hackney Half",
            date=datetime.date(2026, 3, 15),
            training_block=self.block,
            distance_km=21.1,
            feeling="Good",
        )

    def test_brace_delete_get_returns_confirmation_page(self):
        """GET /blocks/<block_id>/b-races/<pk>/delete/ returns 200 with confirmation."""
        url = f'/blocks/{self.block.id}/b-races/{self.b_race.pk}/delete/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Hackney Half')
        self.assertContains(response, 'Delete B Race')

    def test_brace_delete_post_deletes_and_redirects(self):
        """POST to the delete URL deletes the B race and redirects to block_detail."""
        url = f'/blocks/{self.block.id}/b-races/{self.b_race.pk}/delete/'
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, f'/blocks/{self.block.id}/')
        self.assertFalse(BRace.objects.filter(pk=self.b_race.pk).exists())


# -------------------------------------------------------------------
# B5 — block_detail B race management buttons integration test
# -------------------------------------------------------------------

class BlockDetailBRaceButtonsTests(TestCase):
    """Integration tests: block_detail.html has Add/Edit/Delete B race buttons."""

    def setUp(self):
        self.client = Client()
        self.a_race = ARace.objects.create(name='A Race', date=datetime.date(2026, 4, 26))
        self.block = TrainingBlock.objects.create(
            a_race=self.a_race,
            name='Test Block',
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )
        self.b_race = BRace.objects.create(
            training_block=self.block,
            name='Hackney Half',
            date=datetime.date(2026, 3, 15),
            distance_km=21.1,
            feeling='Good',
        )

    def test_block_detail_edit_block_link_present(self):
        """Block detail page contains a link to edit the training block."""
        response = self.client.get(reverse('block_detail', kwargs={'block_id': self.block.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('block_edit', args=[self.block.pk]))
        self.assertContains(response, 'Edit Block')

    def test_block_detail_add_b_race_button_present(self):
        """Block detail page contains 'Add B Race' button with correct HTMX URL."""
        response = self.client.get(reverse('block_detail', kwargs={'block_id': self.block.pk}))
        self.assertEqual(response.status_code, 200)
        add_url = reverse('brace_add', kwargs={'block_pk': self.block.pk})
        self.assertContains(response, f'hx-get="{add_url}"')
        self.assertContains(response, 'Add B Race')

    def test_block_detail_b_race_row_edit_delete_buttons_present(self):
        """Each B race row has Edit (HTMX) and Delete links with correct URLs."""
        response = self.client.get(reverse('block_detail', kwargs={'block_id': self.block.pk}))
        self.assertEqual(response.status_code, 200)
        edit_url = reverse('brace_edit', kwargs={'block_pk': self.block.pk, 'pk': self.b_race.pk})
        delete_url = reverse('brace_delete', kwargs={'block_pk': self.block.pk, 'pk': self.b_race.pk})
        self.assertContains(response, f'hx-get="{edit_url}"')
        self.assertContains(response, 'Edit')
        self.assertContains(response, f'href="{delete_url}"')
        self.assertContains(response, 'Delete')

    def test_block_detail_no_b_races_shows_empty_state_with_add_button(self):
        """Empty B races table shows inline 'Add your first B race' button."""
        b_race = BRace.objects.get(pk=self.b_race.pk)
        b_race.delete()
        response = self.client.get(reverse('block_detail', kwargs={'block_id': self.block.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No B races yet')
        add_url = reverse('brace_add', kwargs={'block_pk': self.block.pk})
        self.assertContains(response, f'hx-get="{add_url}"')
        self.assertContains(response, 'Add your first B race')

    def test_block_detail_htmx_modal_containers_present(self):
        """Page includes the #brace-modal and #brace-edit-modal container divs."""
        response = self.client.get(reverse('block_detail', kwargs={'block_id': self.block.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="brace-modal"')
        self.assertContains(response, 'id="brace-edit-modal"')


class BlockDetailWeekBucketTests(TestCase):
    """Block detail weeks are Monday-anchored calendar weeks clipped to the block."""

    def _block(self, start, end):
        a_race = ARace.objects.create(name='Race', date=end)
        return TrainingBlock.objects.create(
            a_race=a_race,
            name='Week Block',
            start_date=start,
            end_date=end,
        )

    def _run(self, block, activity_id, date, distance_km):
        return RunActivity.objects.create(
            training_block=block,
            activity_id=activity_id,
            date=date,
            distance_km=distance_km,
            duration_minutes=30.0,
            elevation_gain=10.0,
        )

    def _stats(self, block):
        response = self.client.get(reverse('block_detail', kwargs={'block_id': block.pk}))
        self.assertEqual(response.status_code, 200)
        return response.context['weekly_stats']

    def test_weeks_are_monday_anchored(self):
        block = self._block(datetime.date(2026, 11, 1), datetime.date(2027, 2, 21))
        self._run(block, 'week_anchor_1', datetime.date(2026, 11, 1), 5.0)
        self._run(block, 'week_anchor_2', datetime.date(2026, 11, 2), 7.0)
        self._run(block, 'week_anchor_3', datetime.date(2026, 11, 3), 3.0)
        stats = self._stats(block)
        self.assertEqual(len(stats), 2)
        self.assertEqual(stats[0]['week_number'], 1)
        self.assertEqual(stats[0]['week_range'], '01 Nov–01 Nov')
        self.assertEqual(stats[0]['distance'], 5.0)
        self.assertEqual(stats[1]['week_number'], 2)
        self.assertEqual(stats[1]['week_range'], '02 Nov–08 Nov')
        self.assertEqual(stats[1]['run_count'], 2)
        self.assertEqual(stats[1]['distance'], 10.0)

    def test_week_labels_carry_a_date_range(self):
        import re
        block = self._block(datetime.date(2026, 11, 1), datetime.date(2027, 2, 21))
        self._run(block, 'label_1', datetime.date(2026, 11, 1), 5.0)
        self._run(block, 'label_2', datetime.date(2026, 11, 9), 6.0)
        stats = self._stats(block)
        self.assertEqual(len(stats), 3)
        pattern = r'^Week \d+ · \d{2} [A-Za-z]{3}–\d{2} [A-Za-z]{3}$'
        for stat in stats:
            self.assertIn('·', stat['week_label'])
            self.assertRegex(stat['week_label'], pattern)
        self.assertEqual(stats[0]['week_label'], 'Week 1 · 01 Nov–01 Nov')

    def test_four_week_block_has_no_phantom_week(self):
        block = self._block(datetime.date(2026, 7, 20), datetime.date(2026, 8, 16))
        self._run(block, 'four_1', datetime.date(2026, 7, 21), 5.0)
        self._run(block, 'four_2', datetime.date(2026, 7, 28), 6.0)
        self._run(block, 'four_3', datetime.date(2026, 8, 4), 7.0)
        self._run(block, 'four_4', datetime.date(2026, 8, 11), 8.0)
        response = self.client.get(reverse('block_detail', kwargs={'block_id': block.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['block_duration_weeks'], 4)
        stats = response.context['weekly_stats']
        self.assertEqual([s['week_number'] for s in stats], [1, 2, 3, 4])
        self.assertNotIn(5, [s['week_number'] for s in stats])

    def test_interior_empty_week_is_kept_as_zero(self):
        block = self._block(datetime.date(2026, 7, 6), datetime.date(2026, 7, 26))
        self._run(block, 'gap_1', datetime.date(2026, 7, 7), 5.0)
        self._run(block, 'gap_3', datetime.date(2026, 7, 21), 9.0)
        stats = self._stats(block)
        self.assertEqual(len(stats), 3)
        self.assertEqual(stats[1]['run_count'], 0)
        self.assertEqual(stats[1]['distance'], 0)


# -------------------------------------------------------------------
# Section validation (overlaps / gaps), seed button, nav highlight
# -------------------------------------------------------------------

class TrainingBlockSectionValidationTests(TestCase):
    """TrainingBlockSectionForm.clean(): overlap and interior-gap rules."""

    def setUp(self):
        self.race = ARace.objects.create(name='Wide Race', date=datetime.date(2026, 12, 31))
        self.block = TrainingBlock.objects.create(
            a_race=self.race,
            name='Wide Block',
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def _section(self, name, order, start, end):
        return TrainingBlockSection.objects.create(
            training_block=self.block, name=name, order=order,
            start_date=start, end_date=end,
        )

    def test_overlapping_section_rejected(self):
        """A section whose range overlaps an existing one is invalid."""
        self._section('Base', 0, datetime.date(2026, 1, 1), datetime.date(2026, 2, 28))
        form = TrainingBlockSectionForm(
            data={
                'name': 'Overlapping',
                'order': 1,
                'start_date': datetime.date(2026, 2, 15),
                'end_date': datetime.date(2026, 3, 31),
            },
            training_block=self.block,
        )
        self.assertFalse(form.is_valid())
        self.assertIn('overlaps', form.errors['end_date'][0])

    def test_adjacent_sections_allowed(self):
        """A section starting the day after another ends is valid (touching, not overlapping)."""
        self._section('Base', 0, datetime.date(2026, 1, 1), datetime.date(2026, 2, 28))
        form = TrainingBlockSectionForm(
            data={
                'name': 'Next',
                'order': 1,
                'start_date': datetime.date(2026, 3, 1),
                'end_date': datetime.date(2026, 3, 31),
            },
            training_block=self.block,
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_interior_gap_rejected(self):
        """Submitting the middle section B with a start 2+ days after A ends is invalid on start_date."""
        self._section('A', 0, datetime.date(2026, 1, 1), datetime.date(2026, 1, 31))
        section_b = self._section('B', 1, datetime.date(2026, 2, 1), datetime.date(2026, 2, 28))
        self._section('C', 2, datetime.date(2026, 3, 1), datetime.date(2026, 3, 31))
        form = TrainingBlockSectionForm(
            instance=section_b,
            data={
                'name': 'B',
                'order': 1,
                'start_date': datetime.date(2026, 2, 2),
                'end_date': datetime.date(2026, 2, 28),
            },
            training_block=self.block,
        )
        self.assertFalse(form.is_valid())
        self.assertIn('start_date', form.errors)
        self.assertIn('Gap', form.errors['start_date'][0])

    def test_edge_gap_allowed(self):
        """Block 1-28 Nov: first section starting 2 Nov and last ending 28 Nov are valid (open edges)."""
        nov_race = ARace.objects.create(name='November Race', date=datetime.date(2026, 11, 28))
        nov_block = TrainingBlock.objects.create(
            a_race=nov_race,
            name='November Block',
            start_date=datetime.date(2026, 11, 1),
            end_date=datetime.date(2026, 11, 28),
        )
        TrainingBlockSection.objects.create(
            training_block=nov_block, name='Middle', order=1,
            start_date=datetime.date(2026, 11, 10), end_date=datetime.date(2026, 11, 18),
        )
        TrainingBlockSection.objects.create(
            training_block=nov_block, name='Last', order=2,
            start_date=datetime.date(2026, 11, 19), end_date=datetime.date(2026, 11, 28),
        )
        form = TrainingBlockSectionForm(
            data={
                'name': 'First',
                'order': 0,
                'start_date': datetime.date(2026, 11, 2),
                'end_date': datetime.date(2026, 11, 9),
            },
            training_block=nov_block,
        )
        self.assertTrue(form.is_valid(), form.errors)


class BlockSectionSeedAndNavTests(TestCase):
    """Empty-state seed button and nav active highlight on the sections page."""

    def setUp(self):
        self.race = ARace.objects.create(name='Seed Race', date=datetime.date(2026, 4, 26))
        self.block = TrainingBlock.objects.create(
            a_race=self.race,
            name='Seed Block',
            start_date=datetime.date(2026, 1, 5),
            end_date=datetime.date(2026, 4, 26),
        )

    def test_empty_block_shows_seed_button(self):
        """Empty block shows 'Create default sections'; POSTing it creates three sections."""
        url = reverse('block_section_edit', args=[self.block.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Create default sections')

        self.client.post(reverse('block_section_reset_confirm', args=[self.block.pk]))
        self.assertEqual(TrainingBlockSection.objects.filter(training_block=self.block).count(), 3)

    def test_sections_page_highlights_nav(self):
        """Sections page marks the 'Training Blocks' nav link as active."""
        response = self.client.get(reverse('block_section_edit', args=[self.block.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="active">Training Blocks</a>')


class CreateSectionsForBlockTests(TestCase):
    """create_sections_for_block must always produce sane, contiguous, in-block sections."""

    def _make_block(self, name, start, end, race_offset=0):
        race = ARace.objects.create(
            name=f"{name} Race",
            date=end,
        )
        return TrainingBlock.objects.create(
            a_race=race, name=name, start_date=start, end_date=end,
        )

    def _assert_sane(self, block):
        sections = list(block.sections.all().order_by('order'))
        self.assertTrue(sections)
        self.assertEqual(sections[0].start_date, block.start_date)
        self.assertEqual(sections[-1].end_date, block.end_date)
        for s in sections:
            self.assertLessEqual(s.start_date, s.end_date, f"{s.name} is inverted")
            self.assertGreaterEqual(s.start_date, block.start_date)
            self.assertLessEqual(s.end_date, block.end_date)
        for prev, nxt in zip(sections, sections[1:]):
            self.assertEqual(
                nxt.start_date, prev.end_date + datetime.timedelta(days=1),
                f"gap or overlap between {prev.name} and {nxt.name}",
            )

    def test_short_block_is_scaled_not_inverted(self):
        # 4 weeks — this is the case that used to produce a Base covering the whole
        # block and a Race Specific ending before it started.
        block = self._make_block(
            "Short Block", datetime.date(2026, 7, 20), datetime.date(2026, 8, 16)
        )
        create_sections_for_block(block)
        self._assert_sane(block)
        self.assertEqual(block.sections.count(), 3)

    def test_long_block_keeps_standard_proportions(self):
        block = self._make_block(
            "Long Block", datetime.date(2026, 1, 5), datetime.date(2026, 4, 26)
        )
        create_sections_for_block(block)
        self._assert_sane(block)
        sections = list(block.sections.all().order_by('order'))
        self.assertEqual(
            sections[0].end_date,
            block.start_date + datetime.timedelta(weeks=4) - datetime.timedelta(days=1),
        )
        self.assertEqual(
            sections[-1].start_date,
            block.end_date - datetime.timedelta(weeks=2),
        )

    def test_single_day_block_gets_one_section(self):
        day = datetime.date(2026, 5, 1)
        block = self._make_block("One Day", day, day)
        create_sections_for_block(block)
        self._assert_sane(block)
        self.assertEqual(block.sections.count(), 1)


class SectionAddValidationTests(TestCase):
    """Adding a section does not chain, so a new section must still tile: no gap, no overlap."""

    def setUp(self):
        race = ARace.objects.create(name="Add Validation Race", date=datetime.date(2026, 3, 15))
        self.block = TrainingBlock.objects.create(
            a_race=race, name="Add Validation Block",
            start_date=datetime.date(2026, 1, 5), end_date=datetime.date(2026, 3, 15),
        )
        TrainingBlockSection.objects.create(
            training_block=self.block, name='Base', order=0,
            start_date=datetime.date(2026, 1, 5), end_date=datetime.date(2026, 1, 31),
        )
        TrainingBlockSection.objects.create(
            training_block=self.block, name='Taper', order=1,
            start_date=datetime.date(2026, 2, 15), end_date=datetime.date(2026, 3, 15),
        )
        self.url = reverse('block_section_edit', args=[self.block.pk])

    def test_add_gap_to_next_rejected(self):
        response = self.client.post(self.url, {
            'action': 'add', 'name': 'Mid Block', 'order': 2,
            'start_date': datetime.date(2026, 2, 1),
            'end_date': datetime.date(2026, 2, 5),
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Gap between this section')
        self.assertEqual(
            TrainingBlockSection.objects.filter(training_block=self.block).count(), 2
        )

    def test_add_overlapping_next_rejected(self):
        response = self.client.post(self.url, {
            'action': 'add', 'name': 'Mid Block', 'order': 2,
            'start_date': datetime.date(2026, 2, 1),
            'end_date': datetime.date(2026, 2, 20),
        })
        self.assertEqual(response.status_code, 200)
        # Django escapes the apostrophes in "overlaps 'Taper'", so assert on the parts.
        self.assertContains(response, 'overlaps')
        self.assertContains(response, 'Taper')
        self.assertEqual(
            TrainingBlockSection.objects.filter(training_block=self.block).count(), 2
        )
