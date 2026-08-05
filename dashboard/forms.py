from django import forms
from django.core.exceptions import ValidationError
from .models import ARace, BRace, TrainingBlock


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
            'name': forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
            'distance_km': forms.NumberInput(attrs={'class': 'input input-bordered w-full', 'step': '0.01'}),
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
