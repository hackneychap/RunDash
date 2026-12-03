import json
import os
import time
from datetime import date, datetime, timedelta
from django.shortcuts import render, redirect, get_object_or_404
from django.db import transaction
from django.db.models import Sum, Avg, Count
from django.db.models.functions import TruncWeek, TruncMonth
from django.http import HttpResponse
from django.conf import settings
from django_q.tasks import async_task, Task
from .models import RunActivity, TrainingBlock, TrainingBlockSection, BRace
from .forms import ARaceForm, TrainingBlockForm, TrainingBlockSectionForm, BlockDetailsEditForm, BRaceForm
from .tasks import sync_garmin_data

LOCK_FILE = os.path.join(settings.BASE_DIR, 'garmin_sync.lock')
LOCK_TIMEOUT = 1200  # 20 minutes timeout

# Section creation constants
_TAPER_WEEKS = 2
_BASE_WEEKS = 4


def create_sections_for_block(training_block):
    """
    Create the three standard TrainingBlockSections for a new TrainingBlock.

    Sections (in order):
        0 — Base         : first _BASE_WEEKS weeks of the block
        1 — Race Specific: weeks between Base and Taper
        2 — Taper        : final _TAPER_WEEKS weeks of the block (race day)

    On a block too short to hold 4 base weeks + 2 taper weeks, the proportions are
    scaled down so the sections still tile the block: previously a 4-week block got a
    Base covering the whole block plus a Race Specific whose end preceded its start.
    Sections are always contiguous, in order, and inside the block.

    The function is idempotent: if sections already exist it is a no-op.
    """
    if training_block.sections.exists():
        return

    start = training_block.start_date
    race_date = training_block.end_date
    total_days = (race_date - start).days + 1

    if total_days <= 1:
        # A single-day block cannot be split three ways.
        TrainingBlockSection.objects.create(
            training_block=training_block,
            name='Base',
            order=0,
            start_date=start,
            end_date=race_date,
        )
        return

    if total_days >= _BASE_WEEKS * 7 + _TAPER_WEEKS * 7 + 1:
        # Historical shape: Base = 4 weeks from block start, Taper starts exactly
        # _TAPER_WEEKS weeks before race day (15 days including race day, as it always has).
        base_days, taper_days = _BASE_WEEKS * 7, _TAPER_WEEKS * 7 + 1
    else:
        # Scale down, keeping every section at least one day long.
        taper_days = max(1, min(_TAPER_WEEKS * 7 + 1, total_days // 4))
        base_days = max(1, min(_BASE_WEEKS * 7, (total_days - taper_days) // 2))

    base_end = start + timedelta(days=base_days - 1)
    taper_start = race_date - timedelta(days=taper_days - 1)
    race_specific_days = (taper_start - base_end).days - 1

    if race_specific_days < 1:
        # No room for a middle section: Base runs up to the taper.
        TrainingBlockSection.objects.create(
            training_block=training_block,
            name='Base',
            order=0,
            start_date=start,
            end_date=taper_start - timedelta(days=1),
        )
        TrainingBlockSection.objects.create(
            training_block=training_block,
            name='Taper',
            order=1,
            start_date=taper_start,
            end_date=race_date,
        )
        return

    TrainingBlockSection.objects.create(
        training_block=training_block,
        name='Base',
        order=0,
        start_date=start,
        end_date=base_end,
    )
    TrainingBlockSection.objects.create(
        training_block=training_block,
        name='Race Specific',
        order=1,
        start_date=base_end + timedelta(days=1),
        end_date=taper_start - timedelta(days=1),
    )
    TrainingBlockSection.objects.create(
        training_block=training_block,
        name='Taper',
        order=2,
        start_date=taper_start,
        end_date=race_date,
    )


def dashboard(request):
    runs = RunActivity.objects.all().order_by('date')
    
    # ⚡ Bolt Optimization: Combine 3 separate aggregates into a single DB query
    # Reduces N+1 query pattern on the dashboard load
    aggregates = runs.aggregate(
        total_km=Sum('distance_km'),
        total_duration=Sum('duration_minutes'),
        total_elevation=Sum('elevation_gain'),
        avg_tss=Avg('tss')
    )

    total_km = aggregates['total_km'] or 0
    total_duration = aggregates['total_duration'] or 0
    total_elevation = aggregates['total_elevation'] or 0
    avg_tss = aggregates['avg_tss'] or 0
    
    weekly_stats = runs.annotate(week=TruncWeek('date')).values('week').annotate(
        total_km=Sum('distance_km'),
        total_duration=Sum('duration_minutes'),
        total_tss=Sum('tss'),
        total_elevation=Sum('elevation_gain')
    ).order_by('week')
    
    monthly_stats = runs.annotate(month=TruncMonth('date')).values('month').annotate(
        total_km=Sum('distance_km'),
        total_duration=Sum('duration_minutes'),
        total_tss=Sum('tss')
    ).order_by('month')
    
    weekly_labels, weekly_km, weekly_tss, weekly_elevation, weekly_duration = [], [], [], [], []
    for stat in weekly_stats:
        weekly_labels.append(stat['week'].strftime('%Y-%m-%d') if stat['week'] else '')
        weekly_km.append(round(stat['total_km'], 1) if stat['total_km'] else 0)
        weekly_tss.append(round(stat['total_tss'], 1) if stat['total_tss'] else 0)
        weekly_elevation.append(round(stat['total_elevation'], 1) if stat['total_elevation'] else 0)
        weekly_duration.append(round((stat['total_duration'] or 0) / 60, 1))

    monthly_labels, monthly_km = [], []
    for stat in monthly_stats:
        monthly_labels.append(stat['month'].strftime('%Y-%m') if stat['month'] else '')
        monthly_km.append(round(stat['total_km'], 1) if stat['total_km'] else 0)
    
    # Week-vs-week comparison (proportional: same days into the week)
    today = date.today()
    this_week_start = today - timedelta(days=today.weekday())  # Most recent Monday
    last_week_start = this_week_start - timedelta(days=7)
    last_week_same_point = last_week_start + (today - this_week_start)

    this_week_qs = RunActivity.objects.filter(date__gte=this_week_start, date__lte=today)
    last_week_qs = RunActivity.objects.filter(date__gte=last_week_start, date__lte=last_week_same_point)

    tw_agg = this_week_qs.aggregate(
        d=Sum('distance_km'), e=Sum('elevation_gain'),
        dur=Sum('duration_minutes'), t=Sum('tss'))
    lw_agg = last_week_qs.aggregate(
        d=Sum('distance_km'), e=Sum('elevation_gain'),
        dur=Sum('duration_minutes'), t=Sum('tss'))

    tw_dist = round(tw_agg['d'] or 0, 1)
    lw_dist = round(lw_agg['d'] or 0, 1)
    tw_elev = round(tw_agg['e'] or 0, 1)
    lw_elev = round(lw_agg['e'] or 0, 1)
    tw_dur  = round((tw_agg['dur'] or 0) / 60, 1)
    lw_dur  = round((lw_agg['dur'] or 0) / 60, 1)
    tw_tss  = round(tw_agg['t'] or 0, 1)
    lw_tss  = round(lw_agg['t'] or 0, 1)

    def pct(this, last):
        if last == 0:
            return None
        return round(((this - last) / last) * 100, 1)

    context = {
        'total_km': round(total_km, 2),
        'total_duration': round(total_duration / 60, 1), # Hours
        'total_elevation': round(total_elevation, 1),
        'avg_tss': round(avg_tss, 1),
        'weekly_labels': json.dumps(weekly_labels),
        'weekly_km': json.dumps(weekly_km),
        'weekly_tss': json.dumps(weekly_tss),
        'weekly_elevation': json.dumps(weekly_elevation),
        'weekly_duration': json.dumps(weekly_duration),
        'monthly_labels': json.dumps(monthly_labels),
        'monthly_km': json.dumps(monthly_km),
        # Week-vs-week comparison cards
        'tw_dist': tw_dist, 'lw_dist': lw_dist, 'pct_dist': pct(tw_dist, lw_dist),
        'tw_elev': tw_elev, 'lw_elev': lw_elev, 'pct_elev': pct(tw_elev, lw_elev),
        'tw_dur': tw_dur, 'lw_dur': lw_dur, 'pct_dur': pct(tw_dur, lw_dur),
        'tw_tss': tw_tss, 'lw_tss': lw_tss, 'pct_tss': pct(tw_tss, lw_tss),
    }
    return render(request, 'dashboard.html', context)

def trigger_sync(request):
    # Check if lock file exists and is fresh
    if os.path.exists(LOCK_FILE):
        file_age = time.time() - os.path.getmtime(LOCK_FILE)
        if file_age < LOCK_TIMEOUT:
            return HttpResponse("""
                <div id="sync-container" hx-get="/sync-status/active/" hx-trigger="every 5s" hx-swap="outerHTML" class="flex items-center gap-3 p-4 bg-base-200 rounded-xl mt-4">
                    <span class="loading loading-spinner loading-md text-primary"></span>
                    <span class="text-sm font-medium">Syncing with Garmin (checking status)...</span>
                </div>
            """)

    # If no active lock exists, trigger a new sync task
    task_id = async_task(sync_garmin_data)
    
    # Write the task_id to the lock file
    try:
        with open(LOCK_FILE, 'w') as f:
            json.dump({"task_id": task_id, "status": "downloading"}, f, indent=4)
    except IOError:
        pass

    return HttpResponse(f"""
        <div id="sync-container" hx-get="/sync-status/{task_id}/" hx-trigger="every 5s" hx-swap="outerHTML" class="flex items-center gap-3 p-4 bg-base-200 rounded-xl mt-4">
            <span class="loading loading-spinner loading-md text-primary"></span>
            <span class="text-sm font-medium">Syncing with Garmin (this may take several minutes)...</span>
        </div>
    """)


def sync_status(request, task_id):
    if not os.path.exists(LOCK_FILE):
        return HttpResponse("""
            <div class="alert alert-success mt-4">
                <svg xmlns="http://www.w3.org/2000/svg" class="stroke-current shrink-0 h-6 w-6" fill="none" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
                <span>Sync complete! Refreshing...</span>
            </div>
            <script>setTimeout(() => window.location.reload(), 1500);</script>
        """)

    try:
        with open(LOCK_FILE, 'r') as f:
            status_data = json.load(f)
    except Exception:
        status_data = {}

    status = status_data.get("status")
    active_task_id = status_data.get("task_id", task_id)

    if status == "failed":
        try:
            os.remove(LOCK_FILE)
        except OSError:
            pass
        error_msg = status_data.get("error", "Check logs.")
        return HttpResponse(f"""
            <div class="alert alert-error mt-4">
                <svg xmlns="http://www.w3.org/2000/svg" class="stroke-current shrink-0 h-6 w-6" fill="none" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10 14l2-2m0 0l2-2m-2 2l-2-2m2 2l2 2m7-2a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
                <span>Sync failed: {error_msg}</span>
            </div>
        """)

    if active_task_id:
        task = Task.get_task(active_task_id)
        if task and not task.success:
            try:
                os.remove(LOCK_FILE)
            except OSError:
                pass
            return HttpResponse("""
                <div class="alert alert-error mt-4">
                    <svg xmlns="http://www.w3.org/2000/svg" class="stroke-current shrink-0 h-6 w-6" fill="none" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10 14l2-2m0 0l2-2m-2 2l-2-2m2 2l2 2m7-2a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
                    <span>Sync task failed. Check worker logs.</span>
                </div>
            """)

    # Map status to nice readable message
    if status == "downloading":
        msg = "Downloading activities from Garmin Connect..."
    elif status == "importing":
        current = status_data.get("current_batch", 1)
        total = status_data.get("total_batches", 1)
        msg = f"Importing runs to database (Batch {current} of {total})..."
    elif status == "finalizing":
        msg = "Finalizing dashboard sync..."
    else:
        msg = "Syncing with Garmin (this may take several minutes)..."

    return HttpResponse(f"""
        <div id="sync-container" hx-get="/sync-status/{task_id}/" hx-trigger="every 5s" hx-swap="outerHTML" class="flex items-center gap-3 p-4 bg-base-200 rounded-xl mt-4">
            <span class="loading loading-spinner loading-md text-primary"></span>
            <span class="text-sm font-medium">{msg}</span>
        </div>
    """)


def block_compare(request):
    """
    Compare two training blocks aligned by weeks out from race date.
    
    The race date is the anchor - we count backwards from it.
    Both blocks are plotted on the same 'weeks out from race' axis.
    """
    from .models import TrainingBlock, TrainingBlockSection, RunActivity
    from datetime import timedelta
    
    today = date.today()
    
    # Get all blocks ordered by start date
    all_blocks = TrainingBlock.objects.select_related('a_race').order_by('-start_date')
    
    # Auto-detect current block (today is within its dates)
    current_block = None
    for block in all_blocks:
        if block.start_date <= today <= block.end_date:
            current_block = block
            break
    
    # If no current block, use the most recent one
    if current_block is None and all_blocks.exists():
        current_block = all_blocks.first()
    
    # Get the selected comparison block from query params
    compare_block_id = request.GET.get('compare_block')
    compare_block = None
    if compare_block_id:
        compare_block = TrainingBlock.objects.filter(id=compare_block_id).first()
    elif current_block:
        # Default: compare with the next most recent block
        compare_block = all_blocks.exclude(id=current_block.id).first()
    
    # Calculate weeks out from race for a given date in a block
    def get_weeks_out(block, d):
        """Calculate weeks out from race date."""
        delta = block.a_race.date - d
        return delta.days // 7
    
    # Query data for both blocks
    block_a_data = []
    block_b_data = []
    block_a_sections = []
    block_b_sections = []
    
    if current_block and compare_block:
        # Block A (current block) - query all activities
        activities_a = RunActivity.objects.filter(
            training_block=current_block
        ).order_by('date')
        
        # Group by weeks out from race
        weeks_a = {}
        for activity in activities_a:
            weeks_out = get_weeks_out(current_block, activity.date)
            if weeks_out not in weeks_a:
                weeks_a[weeks_out] = {'distance': 0, 'duration': 0, 'elevation': 0, 'tss': 0}
            weeks_a[weeks_out]['distance'] += activity.distance_km
            weeks_a[weeks_out]['duration'] += activity.duration_minutes
            weeks_a[weeks_out]['elevation'] += (activity.elevation_gain or 0)
            weeks_a[weeks_out]['tss'] += (activity.tss or 0)
        
        # Convert to sorted list
        for week_num in sorted(weeks_a.keys(), reverse=True):
            data = weeks_a[week_num]
            block_a_data.append({
                'week': week_num,
                'distance': round(data['distance'], 1),
                'duration': round(data['duration'] / 60, 1),  # Convert to hours
                'elevation': round(data['elevation'], 0),
                'tss': round(data['tss'], 0),
            })
        
        # Block A sections
        sections_a = current_block.sections.all().order_by('order')
        for section in sections_a:
            block_a_sections.append({
                'name': section.name,
                'start_week': get_weeks_out(current_block, section.start_date),
                'end_week': get_weeks_out(current_block, section.end_date),
            })
        
        # Block B (comparison block) - query all activities
        activities_b = RunActivity.objects.filter(
            training_block=compare_block
        ).order_by('date')
        
        # Group by weeks out from race
        weeks_b = {}
        for activity in activities_b:
            weeks_out = get_weeks_out(compare_block, activity.date)
            if weeks_out not in weeks_b:
                weeks_b[weeks_out] = {'distance': 0, 'duration': 0, 'elevation': 0, 'tss': 0}
            weeks_b[weeks_out]['distance'] += activity.distance_km
            weeks_b[weeks_out]['duration'] += activity.duration_minutes
            weeks_b[weeks_out]['elevation'] += (activity.elevation_gain or 0)
            weeks_b[weeks_out]['tss'] += (activity.tss or 0)
        
        # Convert to sorted list
        for week_num in sorted(weeks_b.keys(), reverse=True):
            data = weeks_b[week_num]
            block_b_data.append({
                'week': week_num,
                'distance': round(data['distance'], 1),
                'duration': round(data['duration'] / 60, 1),
                'elevation': round(data['elevation'], 0),
                'tss': round(data['tss'], 0),
            })
        
        # Block B sections
        sections_b = compare_block.sections.all().order_by('order')
        for section in sections_b:
            block_b_sections.append({
                'name': section.name,
                'start_week': get_weeks_out(compare_block, section.start_date),
                'end_week': get_weeks_out(compare_block, section.end_date),
            })
    
    context = {
        'all_blocks': all_blocks,
        'current_block': current_block,
        'compare_block': compare_block,
        'block_a_data': json.dumps(block_a_data),
        'block_b_data': json.dumps(block_b_data),
        'block_a_sections': json.dumps(block_a_sections),
        'block_b_sections': json.dumps(block_b_sections),
        'block_a_name': current_block.name if current_block else 'Current Block',
        'block_b_name': compare_block.name if compare_block else 'Compare Block',
    }
    
    return render(request, 'block_compare.html', context)


def blocks_list(request):
    """List all training blocks with summary stats."""
    today = date.today()
    all_blocks = TrainingBlock.objects.select_related('a_race').prefetch_related(
        'activities', 'b_races'
    ).order_by('-start_date')

    # Annotate each block with stats
    blocks_with_stats = []
    for block in all_blocks:
        # Status determination
        if block.start_date <= today <= block.end_date:
            status = 'active'
        elif today > block.end_date:
            status = 'completed'
        else:
            status = 'upcoming'

        # Duration in weeks
        duration_days = (block.end_date - block.start_date).days
        duration_weeks = max(round(duration_days / 7), 1)

        # Summary stats from prefetched activities (no extra query)
        activities = block.activities.all()
        total_km = sum(a.distance_km or 0 for a in activities)
        total_runs = len(activities)

        # B races count from prefetched (no extra query)
        b_races_count = len(block.b_races.all())

        blocks_with_stats.append({
            'block': block,
            'status': status,
            'duration_weeks': duration_weeks,
            'total_km': round(total_km, 1),
            'total_runs': total_runs,
            'b_races_count': b_races_count,
        })

    # Sort: active first, then completed in reverse date order, then upcoming
    active = [b for b in blocks_with_stats if b['status'] == 'active']
    completed = [b for b in blocks_with_stats if b['status'] == 'completed']
    upcoming = [b for b in blocks_with_stats if b['status'] == 'upcoming']
    sorted_blocks = active + completed + upcoming

    context = {
        'blocks': sorted_blocks,
        'today': today,
    }
    return render(request, 'blocks_list.html', context)


def block_create(request):
    """Create a new A Race and Training Block in one form."""
    if request.method == 'POST':
        race_form = ARaceForm(request.POST, prefix='race')
        block_form = TrainingBlockForm(request.POST, prefix='block')
        if race_form.is_valid() and block_form.is_valid():
            a_race = race_form.save()
            training_block = block_form.save(commit=False)
            training_block.a_race = a_race
            if not training_block.start_date:
                training_block.start_date = a_race.date - timedelta(weeks=TrainingBlock.DEFAULT_BLOCK_LENGTH_WEEKS)
            if not training_block.end_date:
                training_block.end_date = a_race.date
            if not training_block.name:
                training_block.name = f"{a_race.name} Block"
            training_block.save()
            create_sections_for_block(training_block)
            return redirect('block_detail', block_id=training_block.id)
    else:
        race_form = ARaceForm(prefix='race')
        block_form = TrainingBlockForm(prefix='block')

    context = {
        'race_form': race_form,
        'block_form': block_form,
    }
    return render(request, 'block_create.html', context)


def block_edit(request, pk):
    """
    Redirect to the Details tab for the edit UI. Returns 404 if the block
    doesn't exist (otherwise we'd 302 into a 404 from the destination,
    which is misleading).
    """
    from django.http import Http404
    if not TrainingBlock.objects.filter(pk=pk).exists():
        raise Http404("Training block not found")
    return redirect('block_detail_edit', block_pk=pk)


def block_section_edit(request, pk):
    """
    Sections edit tab for a TrainingBlock.

    Handles all actions via POST parameters:
      - action=add    : create a new section
      - action=update : update an existing section (requires section_id)
      - action=delete : delete an existing section (requires section_id)
      - action=reset  : delete all sections and regenerate defaults

    Confirmation required for reset (via confirm_reset field).
    """
    from .models import TrainingBlock, TrainingBlockSection

    try:
        training_block = TrainingBlock.objects.prefetch_related('sections').get(pk=pk)
    except TrainingBlock.DoesNotExist:
        from django.http import Http404
        raise Http404("Training block not found")

    is_htmx = request.headers.get('HX-Request') == 'true'
    sections = training_block.sections.all().order_by('order')
    section_form = None
    form_error = None

    if request.method == 'GET' and ('edit' in request.GET or 'view' in request.GET):
        if 'edit' in request.GET:
            section = get_object_or_404(
                TrainingBlockSection,
                pk=request.GET['edit'],
                training_block=training_block,
            )
            form = TrainingBlockSectionForm(instance=section, training_block=training_block)
            return render(request, 'blocks/_section_edit_row.html', {
                'section': section,
                'form': form,
                'training_block': training_block,
            })
        section = get_object_or_404(
            TrainingBlockSection,
            pk=request.GET['view'],
            training_block=training_block,
        )
        return render(request, 'blocks/_section_display_row.html', {
            'section': section,
            'training_block': training_block,
        })

    if request.method == 'POST':
        action = request.POST.get('action', '')

        if action == 'add':
            section_form = TrainingBlockSectionForm(
                request.POST,
                training_block=training_block,
            )
            if section_form.is_valid():
                section = section_form.save(commit=False)
                section.training_block = training_block
                section.save()
                return redirect('block_section_edit', pk=pk)
            # Invalid add: render the page with the errors instead of falling through to the
            # redirect below, which silently discarded them.
            return render(request, 'blocks/block_edit_sections.html', {
                'training_block': training_block,
                'sections': sections,
                'section_form': section_form,
                'form_error': section_form.errors,
            })

        elif action == 'update':
            section_id = request.POST.get('section_id')
            section = get_object_or_404(
                TrainingBlockSection,
                pk=section_id,
                training_block=training_block,
            )
            section_form = TrainingBlockSectionForm(
                request.POST,
                instance=section,
                training_block=training_block,
            )
            if section_form.is_valid():
                following_moved = False
                with transaction.atomic():
                    section_form.save()
                    following = getattr(section_form, 'chain_next', None)
                    if following is not None:
                        desired_start = section.end_date + timedelta(days=1)
                        if following.start_date != desired_start:
                            following.start_date = desired_start
                            following.save(update_fields=['start_date'])
                            following_moved = True
                if is_htmx:
                    first = render(request, 'blocks/_section_display_row.html', {
                        'section': section,
                        'training_block': training_block,
                    })
                    if following_moved:
                        second = render(request, 'blocks/_section_display_row.html', {
                            'section': following,
                            'training_block': training_block,
                            'oob': True,
                        })
                        return HttpResponse(first.content + second.content)
                    return first
                return redirect('block_section_edit', pk=pk)
            if is_htmx:
                # NOTE: htmx only swaps 2xx responses by default — returning 422 here means the browser
                # silently keeps the user's stale form and never shows the errors. Return 200 with the
                # error-bearing row instead (verified in a real browser 2026-12-03).
                return render(request, 'blocks/_section_edit_row.html', {
                    'section': section,
                    'form': section_form,
                    'training_block': training_block,
                })
            form_error = section_form.errors

        elif action == 'delete':
            section_id = request.POST.get('section_id')
            section = get_object_or_404(
                TrainingBlockSection,
                pk=section_id,
                training_block=training_block,
            )
            section.delete()
            if is_htmx:
                return HttpResponse(status=200)
            return redirect('block_section_edit', pk=pk)

        elif action == 'reset':
            # Reset is no longer handled inline — the form on block_edit_sections.html
            # now links to block_section_reset_confirm, which handles GET (confirm page)
            # and POST (actual reset). This branch is kept for backwards compatibility
            # with any bookmarked POSTs but should not be reachable from the UI.
            pass

        return redirect('block_section_edit', pk=pk)

    context = {
        'training_block': training_block,
        'sections': sections,
        'section_form': section_form,
        'form_error': form_error,
    }
    return render(request, 'blocks/block_edit_sections.html', context)


def block_detail_edit(request, block_pk):
    """Edit the TrainingBlock + A Race details in a single form."""
    training_block = get_object_or_404(
        TrainingBlock.objects.select_related('a_race'),
        pk=block_pk,
    )

    if request.method == 'POST':
        form = BlockDetailsEditForm(request.POST, instance=training_block, arace=training_block.a_race)
        if form.is_valid():
            with transaction.atomic():
                training_block = form.save(commit=False)
                # Sync block fields
                if not training_block.name:
                    training_block.name = f"{form.cleaned_data['a_race_name']} Block"
                training_block.save()
                # Sync A race fields (also inside the transaction so partial saves can't desync dates)
                arace = training_block.a_race
                arace.name = form.cleaned_data.get('a_race_name', arace.name)
                arace.date = form.cleaned_data.get('a_race_date', arace.date)
                arace.goal_time = form.cleaned_data.get('a_race_goal_time', arace.goal_time)
                arace.feeling = form.cleaned_data.get('a_race_feeling', arace.feeling)
                arace.notes = form.cleaned_data.get('a_race_notes', arace.notes)
                arace.save()
            return redirect('block_detail', block_id=training_block.id)
    else:
        form = BlockDetailsEditForm(instance=training_block, arace=training_block.a_race)

    context = {
        'form': form,
        'training_block': training_block,
    }
    return render(request, 'blocks/block_edit_details.html', context)


def block_section_reset_confirm(request, pk):
    """
    Confirmation page for resetting a TrainingBlock's sections to defaults.

    GET  — render confirmation showing the sections that will be deleted.
    POST — actually delete and recreate. Redirects back to section edit.
    """
    training_block = get_object_or_404(
        TrainingBlock.objects.prefetch_related('sections'),
        pk=pk,
    )

    if request.method == 'POST':
        TrainingBlockSection.objects.filter(training_block=training_block).delete()
        create_sections_for_block(training_block)
        return redirect('block_section_edit', pk=pk)

    sections = training_block.sections.all().order_by('order')
    return render(request, 'blocks/block_section_reset_confirm.html', {
        'training_block': training_block,
        'sections': sections,
    })


def _week_start(d):
    return d - timedelta(days=d.weekday())  # Monday of d's week


def block_detail(request, block_id):
    """Detail page for a single training block."""
    from .models import TrainingBlock, ARace, TrainingBlockSection, BRace
    from collections import defaultdict
    from datetime import date
    
    try:
        training_block = TrainingBlock.objects.select_related('a_race').prefetch_related(
            'sections', 'b_races', 'activities'
        ).get(id=block_id)
    except TrainingBlock.DoesNotExist:
        from django.http import Http404
        raise Http404("Training block not found")
    
    a_race = training_block.a_race
    sections = training_block.sections.all()
    b_races = training_block.b_races.all()
    activities = training_block.activities.all().order_by('date')
    
    # Calculate weeks out from race for each run
    # (a_race.date - run.date).days / 7
    for activity in activities:
        days_to_race = (a_race.date - activity.date).days
        activity.weeks_out = round(days_to_race / 7, 1)
    
    # Monday-anchored calendar weeks, clipped to the block's own boundaries
    block_start = training_block.start_date
    block_end = training_block.end_date
    buckets = []
    cursor = _week_start(block_start)
    while cursor <= block_end:
        clipped_start = max(cursor, block_start)
        clipped_end = min(cursor + timedelta(days=6), block_end)
        buckets.append({'key': cursor, 'start': clipped_start, 'end': clipped_end})
        cursor += timedelta(days=7)
    bucket_index = {b['key']: i for i, b in enumerate(buckets)}

    # Group runs by bucket index (0-based position in the full bucket list)
    weekly_data = defaultdict(lambda: {'distance': 0, 'duration': 0, 'elevation': 0, 'tss': 0, 'run_count': 0})

    for activity in activities:
        bucket_i = bucket_index.get(_week_start(activity.date))
        activity.week_number = bucket_i + 1 if bucket_i is not None else None
        if bucket_i is None:
            continue

        weekly_data[bucket_i]['distance'] += activity.distance_km or 0
        weekly_data[bucket_i]['duration'] += activity.duration_minutes or 0
        weekly_data[bucket_i]['elevation'] += activity.elevation_gain or 0
        weekly_data[bucket_i]['tss'] += activity.tss or 0
        weekly_data[bucket_i]['run_count'] += 1

    # Keep buckets with runs, plus empty buckets strictly between the first and last run bucket
    populated = [i for i in range(len(buckets)) if weekly_data.get(i, {}).get('run_count')]
    weekly_stats = []
    if populated:
        for i in range(populated[0], populated[-1] + 1):
            bucket = buckets[i]
            data = weekly_data[i]
            week_number = i + 1
            weekly_stats.append({
                'week_number': week_number,
                'week_label': f"Week {week_number} · {bucket['start']:%d %b}–{bucket['end']:%d %b}",
                'week_range': f"{bucket['start']:%d %b}–{bucket['end']:%d %b}",
                'week_start': bucket['start'],
                'week_end': bucket['end'],
                'distance': round(data['distance'], 1),
                'duration': round(data['duration'] / 60, 1),  # Convert to hours
                'elevation': round(data['elevation'], 0),
                'tss': round(data['tss'], 1),
                'run_count': data['run_count'],
            })

    # Prepare chart data
    chart_labels = [s['week_label'] for s in weekly_stats]
    chart_distance = [s['distance'] for s in weekly_stats]
    chart_tss = [s['tss'] for s in weekly_stats]
    
    # Check if block is active (current date is between start and end)
    today = date.today()
    is_active = training_block.start_date <= today <= training_block.end_date
    
    # Calculate current week number if active
    current_week = None
    if is_active:
        for i, bucket in enumerate(buckets):
            if bucket['start'] <= today <= bucket['end']:
                current_week = i + 1
                break
    
    # Block duration in weeks
    block_duration_weeks = len(buckets)
    
    # Days to race
    days_to_race = (a_race.date - today).days
    
    context = {
        'training_block': training_block,
        'a_race': a_race,
        'sections': sections,
        'b_races': b_races,
        'activities': activities,
        'weekly_stats': weekly_stats,
        'chart_labels': chart_labels,
        'chart_distance': chart_distance,
        'chart_tss': chart_tss,
        'is_active': is_active,
        'current_week': current_week,
        'block_duration_weeks': block_duration_weeks,
        'days_to_race': days_to_race,
        'today': today,
    }
    return render(request, 'block_detail.html', context)


def brace_add(request, block_pk):
    """Add a B race to a training block via modal form.

    GET  ?date=YYYY-MM-DD  — pre-fill runs within ±3 days of date as dropdown.
    POST — bind form, save with training_block=block, redirect to block_detail.
    """
    try:
        block = TrainingBlock.objects.prefetch_related('b_races').get(pk=block_pk)
    except TrainingBlock.DoesNotExist:
        from django.http import Http404
        raise Http404("Training block not found")

    recent_runs = []
    date_param = request.GET.get('date')
    if date_param:
        try:
            ref_date = datetime.strptime(date_param, '%Y-%m-%d').date()
        except ValueError:
            ref_date = None
        if ref_date:
            recent_runs = list(
                RunActivity.objects.filter(
                    date__gte=ref_date - timedelta(days=3),
                    date__lte=ref_date + timedelta(days=3),
                ).order_by('-date')
            )

    if request.method == 'POST':
        form = BRaceForm(request.POST, training_block=block)
        if form.is_valid():
            b_race = form.save(commit=False)
            b_race.training_block = block
            b_race.save()
            return redirect('block_detail', block_id=block_pk)
    else:
        form = BRaceForm(training_block=block)

    context = {
        'form': form,
        'training_block': block,
        'recent_runs': recent_runs,
    }
    return render(request, 'blocks/brace_form.html', context)


def brace_edit(request, block_pk, pk):
    """Edit an existing B race within a training block.

    GET  — render pre-populated form.
    POST — update B race, redirect to block_detail.
    """
    try:
        block = TrainingBlock.objects.get(pk=block_pk)
    except TrainingBlock.DoesNotExist:
        from django.http import Http404
        raise Http404("Training block not found")

    try:
        brace = BRace.objects.get(pk=pk, training_block=block)
    except BRace.DoesNotExist:
        from django.http import Http404
        raise Http404("B race not found")

    if request.method == 'POST':
        form = BRaceForm(request.POST, instance=brace, training_block=block)
        if form.is_valid():
            form.save()
            return redirect('block_detail', block_id=block_pk)
    else:
        form = BRaceForm(instance=brace, training_block=block)

    context = {
        'form': form,
        'training_block': block,
        'brace': brace,
    }
    return render(request, 'blocks/brace_edit_form.html', context)


def brace_delete(request, block_pk, pk):
    """Delete a B race. GET shows confirmation; POST deletes and redirects to block_detail."""
    b_race = get_object_or_404(BRace, pk=pk, training_block_id=block_pk)

    if request.method == 'POST':
        block_id = b_race.training_block_id
        b_race.delete()
        return redirect('block_detail', block_id=block_id)

    return render(request, 'blocks/brace_confirm_delete.html', {'b_race': b_race})
