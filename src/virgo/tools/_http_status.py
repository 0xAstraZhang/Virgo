"""HTTP failure feedback shared by the model-facing web tools."""

import json


def http_failure_status(status, headers):
    retryable = status in (408, 425, 429) or 500 <= status < 600
    fields = {"http_status": status, "retryable": retryable}
    if retry_after := headers.get("Retry-After"):
        fields["Retry-After"] = retry_after[:128]
    return json.dumps(fields, ensure_ascii=False)
