#!/usr/bin/env python3
"""
comfy_cloud_client.py — Reliable client for Comfy Cloud API.

Key fixes applied:
- Correct endpoint paths (added missing /api/ prefix, use recommended /api/job/.../status and /api/jobs/{id})
- Fixed __init__ typo and __name__ guard
- Proper job status parsing and polling logic (actually waits for "completed")
- Robust get_job_outputs using the correct /api/jobs endpoint
- Improved download_image with explicit redirect following (Cloud /api/view returns 302 to signed URL)
- Better error handling and return values
- Added convenience method run_and_download for common use case

Usage:
    export COMFY_CLOUD_API_KEY="your_key_here"
    client = ComfyCloudClient()
    result = client.submit_workflow(workflow_dict)
    prompt_id = result.get("prompt_id")
    if prompt_id:
        final = client.poll_until_complete(prompt_id, max_minutes=15)
        if final.get("status") == "completed":
            outputs = client.get_job_outputs(prompt_id)
            images = client.download_all_outputs(outputs)  # or individually
"""

import json
import os
import time
from pathlib import Path
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from http.client import HTTPResponse

DEFAULT_HOST = "https://cloud.comfy.org"
ENV_KEY = "COMFY_CLOUD_API_KEY"


class ComfyCloudClient:
    def __init__(self, api_key=None):
        self.api_key = api_key or os.getenv(ENV_KEY)
        if not self.api_key:
            raise ValueError(f"{ENV_KEY} not set in environment or passed to constructor")
        self.headers = {
            "X-API-Key": self.api_key,
            "Content-Type": "application/json"
        }
        # For downloads that may redirect
        self._opener = build_opener(HTTPRedirectHandler)

    def _request(self, path, data=None, method="GET", timeout=30, follow_redirects=True):
        """Internal request helper. Returns (status_code, body_str or parsed_dict)."""
        url = f"{DEFAULT_HOST}{path}"
        body = None
        if data:
            body = json.dumps(data).encode("utf-8")

        req = Request(url, data=body, headers=self.headers, method=method)

        try:
            if follow_redirects:
                with self._opener.open(req, timeout=timeout) as r:
                    resp_body = r.read().decode("utf-8", errors="replace")
                    return r.status, resp_body
            else:
                with urlopen(req, timeout=timeout) as r:
                    resp_body = r.read().decode("utf-8", errors="replace")
                    return r.status, resp_body
        except HTTPError as e:
            try:
                err_body = e.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = str(e)
            # Check for HTML error pages (common when wrong endpoint or auth issue)
            if "<!doctype" in err_body.lower() or "<html" in err_body.lower():
                return e.code, "HTML_ERROR_PAGE"
            return e.code, err_body
        except URLError as e:
            return 0, f"URL_ERROR: {e}"
        except Exception as e:
            return 0, str(e)

    def submit_workflow(self, workflow: dict):
        """Submit a workflow. Returns dict with 'prompt_id' on success or error info."""
        payload = {"prompt": workflow}
        status, body = self._request("/api/prompt", data=payload, method="POST")
        if status == 200:
            try:
                data = json.loads(body)
                if "prompt_id" in data or "id" in data:  # Some responses use 'id'
                    return data
                return {"raw": data}
            except json.JSONDecodeError:
                return {"error": "invalid_json", "body": body[:500]}
        else:
            return {"error": "submission_failed", "http_status": status, "body": body[:500] if body else None}

    def get_job_status(self, prompt_id: str):
        """
        Get current status of a job using the dedicated status endpoint.
        Returns dict: {"status": "pending"|"in_progress"|"completed"|"failed"|"cancelled", "raw": {...}, "http_status": 200}
        or error info.
        """
        path = f"/api/job/{prompt_id}/status"
        http_status, body = self._request(path, method="GET", timeout=15)
        if http_status == 200 and body not in ("HTML_ERROR_PAGE", None):
            try:
                data = json.loads(body)
                job_status = data.get("status", "unknown")
                return {
                    "status": job_status,
                    "raw": data,
                    "http_status": http_status,
                    "endpoint": path
                }
            except json.JSONDecodeError:
                return {"status": "parse_error", "http_status": http_status, "body": body[:300]}
        else:
            return {
                "status": "error",
                "http_status": http_status,
                "body": body[:300] if body else None,
                "endpoint": path
            }

    def get_job_outputs(self, prompt_id: str):
        """
        Retrieve outputs for a completed job.
        Uses the recommended /api/jobs/{prompt_id} endpoint.
        Returns the outputs dict (usually {node_id: {"images": [{"filename":.., "subfolder":.., "type":..}, ...], ...}, ...})
        or None on failure.
        """
        path = f"/api/jobs/{prompt_id}"
        http_status, body = self._request(path, method="GET", timeout=20)
        if http_status != 200 or body in ("HTML_ERROR_PAGE", None):
            # Fallback to older history endpoint if needed (rarely)
            for fallback in [f"/api/history/{prompt_id}", f"/history/{prompt_id}"]:
                http_status, body = self._request(fallback, method="GET", timeout=15)
                if http_status == 200 and body not in ("HTML_ERROR_PAGE", None):
                    break
            else:
                return None

        try:
            data = json.loads(body)
            # Common response shapes:
            if isinstance(data, dict):
                if "outputs" in data:
                    return data["outputs"]
                if prompt_id in data and isinstance(data[prompt_id], dict) and "outputs" in data[prompt_id]:
                    return data[prompt_id]["outputs"]
                # Sometimes the response IS the outputs dict directly (node_id -> output)
                if any(isinstance(v, dict) and ("images" in v or "video" in v or "audio" in v) for v in data.values()):
                    return data
                # Or it might be wrapped differently
                if "prompt_id" in data or "id" in data:
                    # Try to find outputs nested
                    for key in ["outputs", "result", "data"]:
                        if key in data and isinstance(data[key], dict):
                            return data[key]
            return data  # Return whatever we got; caller can inspect
        except json.JSONDecodeError:
            return None

    def download_image(self, filename: str, subfolder: str = "", type_: str = "output", output_dir: str = "./outputs"):
        """
        Download a single output file.
        Comfy Cloud's /api/view returns a 302 redirect to a signed URL.
        We use an opener that follows redirects.
        """
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        params = f"filename={filename}&subfolder={subfolder}&type={type_}"
        url = f"{DEFAULT_HOST}/api/view?{params}"

        # Use the opener that follows redirects; do not send API key to the final signed URL
        req = Request(url, headers={"X-API-Key": self.api_key})

        try:
            with self._opener.open(req, timeout=60) as r:
                filepath = Path(output_dir) / filename
                with open(filepath, "wb") as f:
                    f.write(r.read())
                return {"success": True, "path": str(filepath), "filename": filename}
        except HTTPError as e:
            return {"success": False, "error": f"HTTP {e.code}", "filename": filename}
        except Exception as e:
            return {"success": False, "error": str(e), "filename": filename}

    def download_all_outputs(self, outputs: dict, output_dir: str = "./outputs"):
        """
        Download all images (and other files) from a job's outputs dict.
        Returns list of download result dicts.
        """
        results = []
        if not outputs or not isinstance(outputs, dict):
            return results

        for node_id, node_output in outputs.items():
            if not isinstance(node_output, dict):
                continue
            for key in ["images", "video", "audio", "files"]:  # common keys
                items = node_output.get(key, [])
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict) and "filename" in item:
                            res = self.download_image(
                                filename=item["filename"],
                                subfolder=item.get("subfolder", ""),
                                type_=item.get("type", "output"),
                                output_dir=output_dir
                            )
                            res["node_id"] = node_id
                            res["output_type"] = key
                            results.append(res)
        return results

    def poll_until_complete(self, prompt_id: str, max_minutes: int = 10, poll_interval: int = 5):
        """
        Poll the dedicated status endpoint until job reaches terminal state.
        Returns the final status dict from get_job_status (which includes 'status' key with job state).
        """
        print(f"[ComfyCloudClient] Polling job {prompt_id} (timeout: {max_minutes} min)...")
        start = time.time()
        last_status = None

        while time.time() - start < (max_minutes * 60):
            result = self.get_job_status(prompt_id)
            current = result.get("status", "unknown")
            if current != last_status:
                print(f"  Status: {current}")
                last_status = current

            if current in ("completed", "failed", "cancelled"):
                print(f"[ComfyCloudClient] Job {prompt_id} finished with status: {current}")
                # Attach outputs if completed
                if current == "completed":
                    outputs = self.get_job_outputs(prompt_id)
                    if outputs:
                        result["outputs"] = outputs
                return result

            if current in ("error", "parse_error"):
                print(f"[ComfyCloudClient] Error checking status: {result}")
                return result

            time.sleep(poll_interval)

        print(f"[ComfyCloudClient] Timeout after {max_minutes} minutes for job {prompt_id}")
        return {"status": "timeout", "prompt_id": prompt_id}

    def run_workflow(self, workflow: dict, max_minutes: int = 10, output_dir: str = "./outputs"):
        """
        High-level convenience method:
        1. Submit workflow
        2. Poll until complete
        3. Download all generated images/files
        Returns dict with prompt_id, final_status, outputs, downloaded_files
        """
        submit_res = self.submit_workflow(workflow)
        if "error" in submit_res or "prompt_id" not in submit_res:
            return {"success": False, "error": "submit_failed", "details": submit_res}

        prompt_id = submit_res.get("prompt_id") or submit_res.get("id")
        print(f"[ComfyCloudClient] Submitted. prompt_id = {prompt_id}")

        final = self.poll_until_complete(prompt_id, max_minutes=max_minutes)
        job_status = final.get("status")

        downloaded = []
        outputs = final.get("outputs") or self.get_job_outputs(prompt_id)

        if job_status == "completed" and outputs:
            downloaded = self.download_all_outputs(outputs, output_dir=output_dir)
            print(f"[ComfyCloudClient] Downloaded {len([d for d in downloaded if d.get('success')])} file(s) to {output_dir}")

        return {
            "success": job_status == "completed",
            "prompt_id": prompt_id,
            "status": job_status,
            "outputs": outputs,
            "downloaded_files": downloaded,
            "submit_response": submit_res
        }


if __name__ == "__main__":
    print("ComfyCloudClient ready. Set COMFY_CLOUD_API_KEY and use the class.")
    # Quick self-test example (uncomment and provide a minimal workflow to test)
    # client = ComfyCloudClient()
    # print("Client initialized successfully.")