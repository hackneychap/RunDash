"""Signal handlers for dashboard models."""

from django.db.models import Q
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import RunActivity, TrainingBlock


def link_runs_to_block(block, dry_run=False):
    """
    Link any RunActivity whose date falls within block.start_date..end_date
    to this block. If multiple blocks overlap a given run, the one with the
    latest end_date wins (most recent A race).

    Returns linked_count.
    """
    # Unlink runs that were linked to this block but have since fallen
    # outside its date range (e.g. block was shrunk).  Do this BEFORE
    # candidate_runs is evaluated so we work with post-unlink DB state.
    still_linked_to_block = RunActivity.objects.filter(training_block=block)
    out_of_range = still_linked_to_block.exclude(
        Q(date__gte=block.start_date) & Q(date__lte=block.end_date)
    )
    out_of_range.update(training_block=None)

    # Materialize into a list so we see post-unlink DB state (update()
    # modifies DB but leaves in-memory model instances stale).
    candidate_runs = list(
        RunActivity.objects.filter(
            date__gte=block.start_date,
            date__lte=block.end_date,
        )
    )

    linked = 0

    for run in candidate_runs:
        blocks = (
            TrainingBlock.objects.filter(
                start_date__lte=run.date,
                end_date__gte=run.date,
            ).order_by("-end_date")
        )

        best_block = blocks.first()
        if best_block is None:
            continue

        if run.training_block_id != best_block.id:
            if not dry_run:
                run.training_block = best_block
                run.save(update_fields=["training_block"])
            linked += 1

    return linked


@receiver(post_save, sender=TrainingBlock)
def training_block_saved(sender, instance, created, **kwargs):
    """When a TrainingBlock is created or its dates change, re-link runs."""
    # Re-fetch from DB first so we have the saved dates BEFORE linking.
    instance.refresh_from_db()
    link_runs_to_block(instance)
