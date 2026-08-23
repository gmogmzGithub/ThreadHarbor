from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx

JIRA_BASE_URL = "https://example.atlassian.net"
JIRA_PROJECT_KEY = "ISSUE"
FEATURE_REQUEST_LABEL = "feature_request"

JIRA_KEY_RE = re.compile(r"\bISSUE-\d+\b", re.IGNORECASE)
MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024


class JiraError(RuntimeError):
    pass


def normalize_jira_key(value: str) -> str:
    # Any real project key, not just ISSUE: the completed-label flow failed on
    # DATOOLS-285 (2026-08-13) and a MISC filing needed raw REST to route
    # around this validator — ThreadHarbor legitimately touches other projects now.
    key = value.strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9]{1,9}-\d+", key):
        raise JiraError("Jira issue key must look like PROJ-123 (e.g. ISSUE-123).")
    return key


def extract_jira_keys(text: str) -> list[str]:
    seen: set[str] = set()
    keys: list[str] = []
    for match in JIRA_KEY_RE.finditer(text or ""):
        key = match.group(0).upper()
        if key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def jira_issue_url(issue_key: str) -> str:
    return f"{JIRA_BASE_URL}/browse/{issue_key.upper()}"


def jira_upload_filename(path: Path, filename: str | None = None) -> str:
    raw_name = Path(str(filename or path.name or "debug.zip")).name
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._") or "debug.zip"
    return stem


class JiraClient:
    def __init__(self, email: str, api_token: str, *, base_url: str = JIRA_BASE_URL) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            auth=(email, api_token),
            follow_redirects=True,
            headers={"Accept": "application/json"},
            timeout=60.0,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def search(
        self, jql: str, *, fields: list[str] | None = None, max_results: int = 20
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"jql": jql, "maxResults": max_results}
        if fields is not None:
            params["fields"] = ",".join(fields)
        response = await self._client.get("/rest/api/2/search/jql", params=params)
        if response.status_code in {404, 410}:
            response = await self._client.get("/rest/api/2/search", params=params)
        self._raise_for_status(response, "Jira search failed")
        payload = response.json()
        issues = payload.get("issues", []) if isinstance(payload, dict) else []
        if not isinstance(issues, list):
            raise JiraError("Jira search response did not include an issues list.")
        return [issue for issue in issues if isinstance(issue, dict)]

    async def get_issue(self, issue_key: str, *, fields: list[str] | None = None) -> dict[str, Any]:
        key = normalize_jira_key(issue_key)
        params: dict[str, Any] = {}
        if fields is not None:
            params["fields"] = ",".join(fields)
        response = await self._client.get(f"/rest/api/2/issue/{key}", params=params)
        self._raise_for_status(response, f"Jira issue fetch failed for {key}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise JiraError(f"Jira issue fetch failed for {key}: response was not an object.")
        return payload

    async def find_account_id(self, query: str) -> str | None:
        """Resolve a Jira Cloud accountId by email (exact match) or name (best match)."""
        response = await self._client.get(
            "/rest/api/2/user/search", params={"query": query, "maxResults": 10}
        )
        self._raise_for_status(response, f"Jira user search failed for {query!r}")
        users = response.json()
        if not isinstance(users, list):
            return None
        if "@" in query:
            for user in users:
                if str(user.get("emailAddress", "")).strip().lower() == query.strip().lower():
                    return str(user["accountId"]) if user.get("accountId") else None
            return None
        for user in users:
            if user.get("accountId"):
                return str(user["accountId"])
        return None

    async def create_issue(
        self,
        *,
        issue_type: str,
        summary: str,
        description: str,
        labels: list[str] | None = None,
        project_key: str = JIRA_PROJECT_KEY,
        reporter_account_id: str | None = None,
        parent_key: str | None = None,
    ) -> str:
        payload = {
            "fields": {
                "project": {"key": project_key},
                "issuetype": {"name": issue_type},
                "summary": summary,
                "description": description,
            }
        }
        if labels is not None:
            payload["fields"]["labels"] = labels
        if reporter_account_id:
            payload["fields"]["reporter"] = {"id": reporter_account_id}
        if parent_key:
            payload["fields"]["parent"] = {"key": parent_key}
        response = await self._client.post("/rest/api/2/issue", json=payload)
        self._raise_for_status(response, "Jira issue creation failed")
        key = response.json().get("key")
        if not key:
            raise JiraError("Jira issue creation response did not include a key.")
        return str(key)

    async def add_label(self, issue_key: str, label: str) -> None:
        key = normalize_jira_key(issue_key)
        response = await self._client.put(
            f"/rest/api/2/issue/{key}",
            json={"update": {"labels": [{"add": label}]}},
        )
        self._raise_for_status(response, f"Jira label update failed for {key}")

    async def set_parent(self, issue_key: str, parent_key: str) -> None:
        key = normalize_jira_key(issue_key)
        response = await self._client.put(
            f"/rest/api/2/issue/{key}", json={"fields": {"parent": {"key": parent_key}}}
        )
        self._raise_for_status(response, f"Jira parent update failed for {key}")

    async def set_reporter(self, issue_key: str, account_id: str) -> None:
        key = normalize_jira_key(issue_key)
        response = await self._client.put(
            f"/rest/api/2/issue/{key}", json={"fields": {"reporter": {"id": account_id}}}
        )
        self._raise_for_status(response, f"Jira reporter update failed for {key}")

    async def add_comment(self, issue_key: str, body: str) -> str:
        key = normalize_jira_key(issue_key)
        response = await self._client.post(f"/rest/api/2/issue/{key}/comment", json={"body": body})
        self._raise_for_status(response, f"Jira comment creation failed for {key}")
        comment_id = response.json().get("id")
        if not comment_id:
            raise JiraError("Jira comment creation response did not include an id.")
        return str(comment_id)

    async def attach_file(self, issue_key: str, path: Path, *, filename: str | None = None) -> dict[str, Any]:
        key = normalize_jira_key(issue_key)
        upload_name = jira_upload_filename(path, filename)
        with path.open("rb") as handle:
            response = await self._client.post(
                f"/rest/api/2/issue/{key}/attachments",
                headers={"X-Atlassian-Token": "no-check"},
                files={"file": (upload_name, handle, "application/octet-stream")},
            )
        self._raise_for_status(response, f"Jira attachment upload failed for {key}")
        payload = response.json()
        item = payload[0] if isinstance(payload, list) and payload else payload
        if not isinstance(item, dict) or not item.get("id"):
            raise JiraError("Jira attachment upload response did not include an attachment id.")
        return {"id": str(item["id"]), "filename": item.get("filename") or upload_name}

    async def download_attachment(self, attachment_id: str, dest: Path) -> Path:
        response = await self._client.get(f"/rest/api/2/attachment/content/{attachment_id}")
        self._raise_for_status(response, f"Jira attachment download failed for {attachment_id}")
        total = 0
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open("wb") as handle:
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    tmp.unlink(missing_ok=True)
                    raise JiraError(f"Jira attachment download exceeds size limit: {total}>{MAX_DOWNLOAD_BYTES}")
                handle.write(chunk)
        tmp.replace(dest)
        return dest

    def issue_permalink(self, issue_key: str) -> str:
        return jira_issue_url(normalize_jira_key(issue_key))

    @staticmethod
    def _raise_for_status(response: httpx.Response, message: str) -> None:
        if response.status_code < 400:
            return
        body = response.text.replace("\n", " ").strip()
        if len(body) > 300:
            body = body[:300] + "..."
        raise JiraError(f"{message}: HTTP {response.status_code}: {body}")
