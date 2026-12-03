from django import forms
from django.core.exceptions import ValidationError
from .models import ARace, BRace, TrainingBlock, TrainingBlockSection


class ARaceForm(forms.ModelForm):
    class Meta:
        model = ARace
        fields = ['name', 'date', 'goal_time', 'feeling', 'notes']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'input input-bordered w-full'}),
            'name': forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
            'goal_time': forms.TimeInput(attrs={'class': 'input input-bordered w-full'}),
            'feeling': forms.Textarea(attrs={'class': 'textarea textarea-bordered w-full', 'rows': 2}),
            'notes': forms.Textarea(attrs={'class': 'textarea textarea-bordered w-full', 'rows': 2}),
        }


class BlockDetailsEditForm(forms.ModelForm):
    """
    Edit form for TrainingBlock + its A Race fields combined into one save.
    Extends TrainingBlockForm to include ARace name, date, goal_time, feeling, notes.
    In clean(): if A race date is set, block end_date must equal it.
    """

    # ARace fields (editable alongside block fields)
    a_race_name = forms.CharField(
        max_length=200,
        required=False,
        widget=forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
        label="Race name",
    )
    a_race_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'input input-bordered w-full'}),
        label="Race date",
    )
    a_race_goal_time = forms.CharField(
        max_length=20,
        required=False,
        widget=forms.TimeInput(attrs={'class': 'input input-bordered w-full'}),
        label="Goal time (optional)",
    )
    a_race_feeling = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': 'textarea textarea-bordered w-full', 'rows': 2}),
        label="Post-race feeling (optional)",
    )
    a_race_notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': 'textarea textarea-bordered w-full', 'rows': 2}),
        label="Notes (optional)",
    )

    class Meta:
        model = TrainingBlock
        fields = ['name', 'start_date', 'end_date']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
            'start_date': forms.DateInput(attrs={'type': 'date', 'class': 'input input-bordered w-full'}),
            'end_date': forms.DateInput(attrs={'type': 'date', 'class': 'input input-bordered w-full'}),
        }

    def __init__(self, *args, **kwargs):
        self.arace = kwargs.pop('arace', None)
        super().__init__(*args, **kwargs)
        # Pre-populate ARace fields from the existing A race
        if self.arace:
            self.fields['a_race_name'].initial = self.arace.name
            self.fields['a_race_date'].initial = self.arace.date
            self.fields['a_race_goal_time'].initial = self.arace.goal_time
            self.fields['a_race_feeling'].initial = self.arace.feeling
            self.fields['a_race_notes'].initial = self.arace.notes

    def clean(self):
        cleaned_data = super().clean()
        start = cleaned_data.get('start_date')
        end = cleaned_data.get('end_date')
        a_race_date = cleaned_data.get('a_race_date')

        if start and end and end < start:
            raise forms.ValidationError("End date must be after start date.")

        # If A race date is set, block end_date must equal it (auto-sync)
        if a_race_date:
            cleaned_data['end_date'] = a_race_date

        return cleaned_data


class TrainingBlockForm(forms.ModelForm):
    class Meta:
        model = TrainingBlock
        fields = ['name', 'start_date', 'end_date']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'input input-bordered w-full', 'placeholder': 'Leave blank to auto-generate from race name'}),
            'start_date': forms.DateInput(attrs={'type': 'date', 'class': 'input input-bordered w-full'}),
            'end_date': forms.DateInput(attrs={'type': 'date', 'class': 'input input-bordered w-full'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # All three fields are optional — the view's auto-fill handles blanks.
        # Model defaults CharField/DateField to blank=False which ModelForm inherits;
        # we override here so the helper text "Leave blank for ..." is honoured.
        self.fields['name'].required = False
        self.fields['start_date'].required = False
        self.fields['end_date'].required = False

    def clean(self):
        cleaned_data = super().clean()
        start = cleaned_data.get('start_date')
        end = cleaned_data.get('end_date')
        if start and end and end < start:
            raise forms.ValidationError("End date must be after start date.")
        return cleaned_data


class TrainingBlockSectionForm(forms.ModelForm):
    """Form for adding/editing a TrainingBlockSection within a given block."""

    class Meta:
        model = TrainingBlockSection
        fields = ['name', 'start_date', 'end_date', 'order']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
            'start_date': forms.DateInput(attrs={'type': 'date', 'class': 'input input-bordered w-full'}),
            'end_date': forms.DateInput(attrs={'type': 'date', 'class': 'input input-bordered w-full'}),
            'order': forms.NumberInput(attrs={'class': 'input input-bordered w-full', 'min': 0}),
        }

    def __init__(self, *args, **kwargs):
        self.training_block = kwargs.pop('training_block', None)
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned_data = super().clean()
        start = cleaned_data.get('start_date')
        end = cleaned_data.get('end_date')
        order = cleaned_data.get('order')
        self.chain_next = None

        if self.training_block:
            # Dates must fall within the parent block range
            if start and start < self.training_block.start_date:
                self.add_error('start_date', 'Section start date cannot be before block start date.')
            if end and end > self.training_block.end_date:
                self.add_error('end_date', 'Section end date cannot be after block end date.')
            if start and end and end < start:
                self.add_error('end_date', 'Section end date must be after start date.')

            # Order must be unique within this block (exclude current instance on update)
            if order is not None:
                qs = TrainingBlockSection.objects.filter(
                    training_block=self.training_block,
                    order=order,
                )
                if self.instance and self.instance.pk:
                    qs = qs.exclude(pk=self.instance.pk)
                if qs.exists():
                    self.add_error('order', 'A section with this order already exists in this block.')

            if start and end and 'start_date' not in self.errors and 'end_date' not in self.errors:
                others_qs = TrainingBlockSection.objects.filter(training_block=self.training_block)
                if self.instance and self.instance.pk:
                    others_qs = others_qs.exclude(pk=self.instance.pk)
                others = sorted(others_qs, key=lambda o: o.start_date)

                # Chaining only applies to an UPDATE of an existing section: the view moves `following`
                # to start at our end + 1. On an ADD nothing chains, so the following section must be
                # validated normally (overlap and gap both still count).
                is_update = bool(self.instance and self.instance.pk)
                following = None
                if is_update:
                    following = min(
                        (o for o in others if o.start_date > start),
                        key=lambda o: o.start_date,
                        default=None,
                    )
                self.chain_next = following

                # Rule A: no overlaps (touching ranges are allowed); an overlapping `following` is chained instead
                overlap = next(
                    (o for o in others if o is not following and o.start_date <= end and o.end_date >= start),
                    None,
                )
                if overlap:
                    self.add_error(
                        'end_date',
                        f"This section overlaps '{overlap.name}' "
                        f"({overlap.start_date:%d %b %Y} - {overlap.end_date:%d %b %Y}).",
                    )
                if following and end >= following.end_date:
                    self.add_error(
                        'end_date',
                        f"Extending this section to {end:%d %b %Y} would leave no room for '{following.name}' "
                        f"(it ends {following.end_date:%d %b %Y}).",
                    )
                elif not overlap:
                    # Rule B: no gaps between adjacent sections; the block's own edges stay open,
                    # because a block can begin mid-week while sections are Monday-anchored.
                    prev = next((o for o in reversed(others) if o.end_date < start), None)
                    if prev and (start - prev.end_date).days > 1:
                        self.add_error(
                            'start_date',
                            f"Gap between '{prev.name}' (ends {prev.end_date:%d %b %Y}) and this section.",
                        )
                    # Forward gaps are only an error when nothing will be chained into them (i.e. on add).
                    if following is None:
                        nxt = next((o for o in others if o.start_date > end), None)
                        if nxt and (nxt.start_date - end).days > 1:
                            self.add_error(
                                'end_date',
                                f"Gap between this section and '{nxt.name}' (starts {nxt.start_date:%d %b %Y}).",
                            )

        return cleaned_data


class BRaceForm(forms.ModelForm):
    """BRaceForm supports two modes:
    - from-scratch: manual entry for future B races
    - from-run: pre-fill from an existing RunActivity (linked_run_id set)

    The training_block is set by the view from the URL — not exposed as a form field.
    """

    linked_run_id = forms.IntegerField(required=False, widget=forms.HiddenInput())

    class Meta:
        model = BRace
        fields = ['name', 'date', 'distance_km', 'feeling', 'notes']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'input input-bordered w-full'}),
            'name': forms.TextInput(attrs={'class': 'input input-bordered w-full', 'autofocus': 'autofocus'}),
            'distance_km': forms.NumberInput(attrs={'class': 'input input-bordered w-full', 'step': '0.1', 'min': '0'}),
            'feeling': forms.Textarea(attrs={'class': 'textarea textarea-bordered w-full', 'rows': 2}),
            'notes': forms.Textarea(attrs={'class': 'textarea textarea-bordered w-full', 'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        self.training_block = kwargs.pop('training_block', None)
        super().__init__(*args, **kwargs)

    def clean_date(self):
        date = self.cleaned_data.get('date')
        if not date or not self.training_block:
            return date
        block = self.training_block
        if date < block.start_date or date > block.end_date:
            raise ValidationError(
                f"B race date must be within the block range "
                f"({block.start_date.strftime('%Y-%m-%d')} – {block.end_date.strftime('%Y-%m-%d')})."
            )
        return date

    def clean(self):
        cleaned_data = super().clean()
        date = cleaned_data.get('date')
        distance = cleaned_data.get('distance_km')
        # For past/today races, enforce a sensible distance range.
        if date and distance is not None:
            from datetime import date as date_class
            if date <= date_class.today():
                if distance <= 0 or distance > 500:
                    raise ValidationError(
                        "Distance must be greater than 0 km and cannot exceed 500 km."
                    )
        return cleaned_data
