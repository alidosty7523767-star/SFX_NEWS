"""
Called by bot.py after the nightly post.
Creates one-time cron-job.org jobs (one per distinct release time, +1 minute) that trigger
the GitHub workflow results.yml. Old SFX-result-* jobs are deleted first.

Needs env: CRONJOB_API_KEY, GH_DISPATCH_TOKEN, GITHUB_REPOSITORY (set automatically by GitHub)
"""
import os
import time
from datetime import timedelta

import requests

import bot

API = "https://api.cron-job.org"
PREFIX = "SFX-result-"


def schedule_results(events, delay_min=1):
    key = os.getenv("CRONJOB_API_KEY")
    gh = os.getenv("GH_DISPATCH_TOKEN")
    repo = os.getenv("GITHUB_REPOSITORY")
    if not (key and gh and repo):
        print("Result jobs not scheduled (CRONJOB_API_KEY / GH_DISPATCH_TOKEN missing).")
        return
    h = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    branch = os.getenv("GITHUB_REF_NAME", "main")

    r = requests.get(f"{API}/jobs", headers=h, timeout=30)
    r.raise_for_status()
    for j in r.json().get("jobs", []):
        if (j.get("title") or "").startswith(PREFIX):
            requests.delete(f"{API}/jobs/{j['jobId']}", headers=h, timeout=30)
            time.sleep(0.5)

    for t in sorted({e["dt"] for e in events}):
        run = t + timedelta(minutes=delay_min)
        end = run + timedelta(minutes=30)
        job = {
            "url": f"https://api.github.com/repos/{repo}/actions/workflows/results.yml/dispatches",
            "title": f"{PREFIX}{run:%Y%m%d-%H%M}",
            "enabled": True,
            "saveResponses": True,
            "requestMethod": 1,  # POST
            "extendedData": {
                "headers": {
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {gh}",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "Content-Type": "application/json",
                    "User-Agent": "sfx-news-bot",
                },
                "body": f'{{"ref":"{branch}"}}',
            },
            "schedule": {
                "timezone": bot.TZ_NAME,
                "expiresAt": int(end.strftime("%Y%m%d%H%M%S")),
                "hours": [run.hour], "minutes": [run.minute],
                "mdays": [run.day], "months": [run.month], "wdays": [-1],
            },
        }
        resp = requests.put(f"{API}/jobs", headers=h, json={"job": job}, timeout=30)
        resp.raise_for_status()
        print(f"Scheduled result check at {run:%Y-%m-%d %H:%M} ({bot.TZ_NAME})")
        time.sleep(13)  # cron-job.org allows max 5 job creations per minute
