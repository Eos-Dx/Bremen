#!/usr/bin/python3
"""Host-local, lock-serialized retention. No force, prune, volumes or cache operations."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import controller as c

NAME = re.compile(r"bremen-cd-(8080|8081)-([0-9a-f]{12})-[0-9a-f]{6}\Z")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}\Z")
CONTAINER = re.compile(r"[0-9a-f]{64}\Z")


def repository_image(image, repo):
    """Only untagged, single-repository ECR runtime images are eligible."""
    digests = image.get("RepoDigests") or []
    return (bool(digests) and all(isinstance(x, str) and x.startswith(repo + "@")
                                 and c.DIGEST.fullmatch(x[len(repo) + 1:]) for x in digests)
            and not [x for x in image.get("RepoTags") or [] if x != "<none>:<none>"]
            and bool(IMAGE.fullmatch(image.get("Id", ""))))


def protected(st):
    slots = [st.get("active"), st.get("previous")]
    c.require(all(isinstance(s, dict) and s.get("managed") is True and
                  NAME.fullmatch(s.get("name", "")) and IMAGE.fullmatch(s.get("image_id", ""))
                  and c.DIGEST.fullmatch(s.get("digest", "")) for s in slots),
              "two managed slots required for retention")
    c.require(slots[0]["name"] != slots[1]["name"], "invalid protected slots")
    return {s["name"] for s in slots}, {s["image_id"] for s in slots}


def eligible_container(row, names, images, repo, image):
    name = row.get("Name", "").removeprefix("/")
    match = NAME.fullmatch(name)
    labels = row.get("Config", {}).get("Labels") or {}
    state = row.get("State", {})
    return (bool(match) and name not in names and row.get("Image") not in images
            and bool(CONTAINER.fullmatch(row.get("Id", "")))
            and labels.get("bremen.cd.managed") == "true"
            and state.get("Running") is False and state.get("Status") in {"exited", "created", "dead"}
            and image.get("Id") == row.get("Image") and repository_image(image, repo)
            and any(x.split("@sha256:")[-1].startswith(match[2]) for x in image["RepoDigests"]))


def container_rows():
    ids = c.docker("ps", "-aq", "--no-trunc", stage="retention list").stdout.decode().splitlines()
    c.require(all(CONTAINER.fullmatch(i) for i in ids), "invalid Docker inventory")
    return [c.inspect(i) for i in ids]


def image_rows():
    ids = set(c.docker("image", "ls", "-aq", "--no-trunc", stage="retention image list").stdout.decode().splitlines())
    c.require(all(IMAGE.fullmatch(i) for i in ids), "invalid image inventory")
    return [c.inspect(i, image=True) for i in sorted(ids)]


def eligible_image(image, repo, protected_ids, used, approved):
    return (repository_image(image, repo) and image["Id"] not in protected_ids | used
            and repo + "@" + approved not in image["RepoDigests"])


def retain(cfg, st, apply=False):
    c.require(not c.TXN.exists(), "transaction exists; retention refused")
    names, images = protected(st)
    active, previous = st["active"], st["previous"]
    for slot, running in ((active, True), (previous, False)):
        row = c.inspect(slot["name"])
        c.require(row["Image"] == slot["image_id"] and row["State"]["Running"] is running
                  and (row["Config"].get("Labels") or {}).get("bremen.cd.managed") == "true",
                  "protected slot identity/state mismatch")
    c.require(c.health(active) and not c.status(active)["draining"], "active not ready for retention")
    c.proxy_health(cfg, active)
    repo = cfg["registry"] + "/" + cfg["repository"]
    approved = c.approved(cfg)
    rows = container_rows()
    inventory = {i["Id"]: i for i in image_rows()}
    candidates = [row for row in rows if eligible_container(row, names, images, repo,
                   inventory.get(row.get("Image"), {}))
                  and repo + "@" + approved not in inventory[row["Image"]]["RepoDigests"]]
    removed_ids = {row["Id"] for row in candidates}
    for row in candidates:
        print(json.dumps({"retention": "remove_container" if apply else "plan_container", "name": row["Name"]}))
        if apply:
            fresh = c.inspect(row["Id"])
            image = c.inspect(row["Image"], image=True)
            c.require(eligible_container(fresh, names, images, repo, image)
                      and repo + "@" + c.approved(cfg) not in image["RepoDigests"], "retention candidate changed")
            c.docker("container", "rm", row["Id"], stage="retention container removal")
    # Re-list actual references after container removals. Dry-run simulates only our own plan.
    used = {row["Image"] for row in (container_rows() if apply else rows)
            if apply or row["Id"] not in removed_ids}
    for image in (image_rows() if apply else inventory.values()):
        if eligible_image(image, repo, images, used, approved):
            print(json.dumps({"retention": "remove_image" if apply else "plan_image", "id": image["Id"]}))
            if apply:
                fresh = c.inspect(image["Id"], image=True)
                refs = {r["Image"] for r in container_rows()}
                c.require(eligible_image(fresh, repo, images, refs, c.approved(cfg)), "retention image changed")
                c.docker("image", "rm", image["Id"], stage="retention image removal")
    print("RETENTION PASS" if apply else "RETENTION PLAN PASS")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="remove only eligible local objects; default is dry-run")
    args = parser.parse_args()
    c.require(os.geteuid() == 0, "root required")
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    os.environ["CURL_CA_BUNDLE"] = "/etc/bremen/cd/origin-ca.pem"
    os.umask(0o077)
    with open(Path(c.BASE) / "lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("RETENTION SKIPPED: controller busy")
            return
        if c.TXN.exists():
            print("RETENTION SKIPPED: transaction exists")
            return
        retain(c.load(c.CONFIG), c.load(c.STATE), args.apply)


if __name__ == "__main__":
    try:
        main()
    except (c.Blocked, OSError, ValueError, KeyError) as exc:
        print("RETENTION BLOCKED: " + (str(exc) if isinstance(exc, c.Blocked) else type(exc).__name__), file=sys.stderr)
        sys.exit(1)
