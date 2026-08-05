from django import forms
from .models import ARace, TrainingBlock, TrainingBlockSection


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

        return cleaned_data
