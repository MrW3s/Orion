"""Shape checks for the Settings > AI sections and the AI insights pages.
The rules themselves are in services.py and advisor.py."""
from django import forms

from .models import Provider

DATE = forms.DateInput(attrs={"type": "date"})


class AIModelForm(forms.Form):
    provider = forms.ChoiceField(choices=[("", "None (no AI model)")] + Provider.choices, required=False)
    model = forms.CharField(label="Model name", max_length=120, required=False,
                            widget=forms.TextInput(attrs={"placeholder": "e.g. claude-sonnet-4-5",
                                                          "autocomplete": "off"}))
    base_url = forms.CharField(label="Base URL (optional)", max_length=300, required=False,
                               widget=forms.TextInput(attrs={"placeholder": "Leave blank for the provider's default",
                                                             "autocomplete": "off"}))
    api_key = forms.CharField(label="API key", max_length=400, required=False, strip=True,
                              widget=forms.PasswordInput(attrs={"autocomplete": "off"}))
    remove_key = forms.BooleanField(label="Remove the saved key", required=False)


class TokenForm(forms.Form):
    name = forms.CharField(label="Name", max_length=60, required=False,
                           widget=forms.TextInput(attrs={"placeholder": "e.g. Claude Desktop on my laptop"}))


class DeadlineForm(forms.Form):
    deadline = forms.DateField(required=False, widget=DATE,
                               error_messages={"invalid": "Enter a date."})


class CapacityForm(forms.Form):
    work_days = forms.FloatField(label="Estimated work (task-days)", min_value=0.5, max_value=10000,
                                 error_messages={"required": "Estimate the work in task-days."})
    start_date = forms.DateField(label="Starts", widget=DATE)
    deadline = forms.DateField(label="Due", widget=DATE)
    member_ids = forms.TypedMultipleChoiceField(label="People (leave empty for everyone)", coerce=int,
                                                required=False, widget=forms.CheckboxSelectMultiple)

    def __init__(self, *args, staff=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["member_ids"].choices = [(u.pk, u.get_username()) for u in staff]

    def clean(self):
        data = super().clean()
        if data.get("start_date") and data.get("deadline") and data["deadline"] < data["start_date"]:
            self.add_error("deadline", "The due date can't be before the start.")
        return data


class DescribeTaskForm(forms.Form):
    text = forms.CharField(label="Describe a task", max_length=500,
                           widget=forms.TextInput(attrs={"placeholder": "e.g. bob builds the pricing page after "
                                                                        "the visual design, 3 days"}),
                           error_messages={"required": "Describe the task first."})


class BriefForm(forms.Form):
    brief = forms.CharField(label="Client brief", max_length=8000,
                            widget=forms.Textarea(attrs={"rows": 10, "placeholder":
                                                         "Paste the brief, an email from the client, or a list of what "
                                                         "needs doing, one item per line."}),
                            error_messages={"required": "Paste the brief first."})
    start_date = forms.DateField(label="Start work on", required=False, widget=DATE)


class ClientUpdateForm(forms.Form):
    text = forms.CharField(label="Update for the client", max_length=4000,
                           widget=forms.Textarea(attrs={"rows": 9}),
                           error_messages={"required": "Write the update first."})
