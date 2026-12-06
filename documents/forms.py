from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth import get_user_model


class UploadForm(forms.Form):
    source = forms.FileField(label="Invoice or receipt", widget=forms.ClearableFileInput(attrs={
        "accept": ".png,.jpg,.jpeg,.pdf", "aria-describedby": "upload-help", "class": "file-input",
    }))


class VersionForm(forms.Form):
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)


class DeleteForm(VersionForm):
    confirm = forms.BooleanField(label="Delete this document, its original, OCR output, drafts and every retained CSV bundle involving it.")


class SignUpForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].widget.attrs.update({"autocomplete": "username", "autofocus": True})
        self.fields["password1"].widget.attrs["autocomplete"] = "new-password"
        self.fields["password2"].widget.attrs["autocomplete"] = "new-password"


class CorrectionForm(VersionForm):
    revision = forms.UUIDField(widget=forms.HiddenInput)
    supplier = forms.CharField(required=False, max_length=200, label="Supplier")
    document_number = forms.CharField(required=False, max_length=128, label="Document number")
    document_date = forms.CharField(required=False, max_length=64, label="Printed date")
    confirmed_date = forms.DateField(required=False, input_formats=["%Y-%m-%d"], label="Date interpretation (if needed)",
                                     widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    date_confirmed = forms.BooleanField(required=False, label="I checked the date against the source")
    date_reason = forms.CharField(required=False, max_length=1000, label="Date interpretation reason")
    currency = forms.ChoiceField(required=False, choices=[("", "Leave unresolved"), ("USD", "USD"), ("ZWG", "ZiG / ZWG")])
    currency_confirmed = forms.BooleanField(required=False, label="I checked or explicitly declared the currency")
    currency_reason = forms.CharField(required=False, max_length=1000, label="Currency declaration reason (required when not established by the source)")
    subtotal = forms.CharField(required=False, max_length=80)
    tax = forms.CharField(required=False, max_length=80)
    total = forms.CharField(required=False, max_length=80)
    document_kind = forms.ChoiceField(choices=[("UNKNOWN", "Unresolved"), ("INVOICE", "Invoice"), ("RECEIPT", "Receipt")])
    tax_presentation = forms.ChoiceField(label="Tax treatment", choices=[("UNKNOWN", "Unresolved / not applicable"), ("EXCLUSIVE", "Tax added separately"), ("INCLUSIVE", "Tax included in total")])
    tax_confirmed = forms.BooleanField(required=False, label="I checked the tax treatment")
    tax_reason = forms.CharField(required=False, max_length=1000, label="Tax treatment reason (if unresolved)")
    adjustments_present = forms.BooleanField(required=False, label="Other discounts or charges affect these amounts")
    row_status = forms.ChoiceField(label="Line-item declaration", choices=[("COMPLETE", "Complete — all line items checked"),
        ("PARTIAL", "Partial — header-only use"), ("UNSUPPORTED", "Unsupported — header-only use"),
        ("UNREADABLE", "Unreadable — header-only use"), ("NOT_PRESENT", "No line items printed — header-only use")])
    row_reason = forms.CharField(required=False, max_length=1000, label="Line-item declaration reason")
    rows_confirmed = forms.BooleanField(required=False, label="I inspected the line items and the declaration above")
    optional_absences_confirmed = forms.BooleanField(required=False, label="I checked the missing optional fields")
    absence_reason = forms.CharField(required=False, max_length=1000, label="Why optional fields are missing")
    notes = forms.CharField(required=False, max_length=1000, label="Correction note", widget=forms.Textarea(attrs={"rows": 2}))


class LineItemForm(forms.Form):
    id = forms.UUIDField(required=False, widget=forms.HiddenInput)
    description = forms.CharField(required=False, max_length=500)
    quantity = forms.CharField(required=False, max_length=80)
    unit_price = forms.CharField(required=False, max_length=80, label="Unit price")
    amount = forms.CharField(required=False, max_length=80, label="Row amount")


LineItemFormSet = forms.formset_factory(LineItemForm, extra=1, max_num=10, absolute_max=10, validate_max=True, can_delete=True)


class FindingForm(VersionForm):
    fingerprint = forms.CharField(min_length=64, max_length=64, widget=forms.HiddenInput)
    reason = forms.CharField(max_length=1000, label="Reason for accepting this discrepancy")


class DuplicateDecisionForm(forms.Form):
    left_version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    right_version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    fingerprint = forms.CharField(min_length=64, max_length=64, widget=forms.HiddenInput)
    decision = forms.ChoiceField(choices=[("SEPARATE", "Keep separately"), ("DUPLICATE", "Duplicate")])
    reason = forms.CharField(max_length=1000)


class ExportConfirmForm(forms.Form):
    token = forms.CharField(max_length=16000, widget=forms.HiddenInput)
    exclude_blocked = forms.BooleanField(required=False, label="Exclude the blocked records listed above")
    include_duplicates = forms.BooleanField(required=False, label="Include the confirmed duplicates listed above")
    duplicate_reason = forms.CharField(required=False, max_length=1000, label="Reason for including confirmed duplicates",
                                       widget=forms.Textarea(attrs={"rows": 2}))


class HostedConsentForm(forms.Form):
    token = forms.CharField(max_length=16000, widget=forms.HiddenInput)
    consent = forms.BooleanField(label="I authorise one call sending this OCR text to the provider/model shown, and understand it may incur charges.")
