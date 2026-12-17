#!/usr/bin/env python3
"""Discover the latest PHP patch release for each maintained line (versions.json)
and emit a GitHub Actions build matrix."""
import base64
import functools
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

IMAGE = os.environ.get("IMAGE", "docker.io/lucidmodules/docker-magento2-php")


RETRY_STATUSES = {403, 429, 500, 502, 503, 504}
REGISTRY = "https://registry-1.docker.io"
REGISTRY_AUTH = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"


def fetch_json(url, headers=None, attempts=5):
    """GET a JSON document, retrying transient failures with exponential backoff.
    Returns (data, response headers)."""
    headers = {"User-Agent": "lucidmodules-ci", **(headers or {})}
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.load(response), response.headers
        except urllib.error.URLError as exc:  # HTTPError is a subclass
            status = getattr(exc, "code", None)
            if attempt == attempts or (status is not None and status not in RETRY_STATUSES):
                raise
            delay = 2 ** attempt
            print(f"::warning::{url}: {exc}; retrying in {delay}s ({attempt}/{attempts - 1})", file=sys.stderr)
            time.sleep(delay)


def get_json(url):
    return fetch_json(url)[0]


@functools.lru_cache(maxsize=None)
def registry_token(repo):
    """Docker Hub pull token for repo. Logged in when DOCKER_PASSWORD is set: anonymous pulls are limited
    per IP, and GitHub-hosted runners share IPs. Pull requests from forks get no secrets and fall back to
    anonymous. The user is the image's namespace: the workflow must not pass the DOCKER_USERNAME secret,
    because GitHub then drops every job output containing it, and every image tag does."""
    headers = {}
    if password := os.environ.get("DOCKER_PASSWORD"):
        user = IMAGE.removeprefix("docker.io/").split("/")[0]
        headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    return fetch_json(REGISTRY_AUTH.format(repo=repo), headers)[0]["token"]


def next_link(link_header, base_url):
    if link_header and (m := re.search(r'<([^>]+)>;\s*rel="next"', link_header)):
        return urllib.parse.urljoin(base_url, m.group(1))
    return None


@functools.lru_cache(maxsize=None)
def hub_tags(repo):
    """All tags of a Docker Hub repository, fetched through the registry API (the same
    endpoint `docker pull` uses). hub.docker.com's web API intermittently answers
    anonymous requests from GitHub-hosted runners with 403, the registry does not."""
    token = registry_token(repo)
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{REGISTRY}/v2/{repo}/tags/list"
    tags = []
    while url:
        data, response_headers = fetch_json(url, headers)
        tags += data.get("tags") or []
        url = next_link(response_headers.get("Link"), url)
    return tuple(tags)


def latest_php(line):
    pattern = re.compile(rf"{re.escape(line)}\.(\d+)-fpm")
    patches = [int(m.group(1)) for t in hub_tags("library/php") if (m := pattern.fullmatch(t))]
    return f"{line}.{max(patches)}" if patches else None


# Hourly runs build only what is missing or stale. Every image records the digest of the base image it was
# built on (OCI annotation on the image index, set by the workflow). A tag is rebuilt when it doesn't exist
# yet (a new PHP patch release) or when its base image digest has changed since (the base was rebuilt, e.g.
# for Debian security fixes). FORCE=true (weekly run, pushes, pull requests, manual) builds everything.
FORCE = os.environ.get("FORCE", "").lower() == "true"
IMAGE_REPO = IMAGE.removeprefix("docker.io/")
BASE_DIGEST_ANNOTATION = "org.opencontainers.image.base.digest"
INDEX_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
])


def registry_manifest(repo, ref, method):
    """(index JSON, or None for HEAD; digest) of repo:ref, or None when the tag doesn't exist.
    HEAD requests don't count towards Docker Hub's pull rate limit; GET requests do."""
    req = urllib.request.Request(f"{REGISTRY}/v2/{repo}/manifests/{ref}", method=method, headers={
        "Authorization": f"Bearer {registry_token(repo)}", "Accept": INDEX_ACCEPT, "User-Agent": "lucidmodules-ci"})
    for attempt in range(1, 6):
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                body = json.load(response) if method == "GET" else None
                return body, response.headers["Docker-Content-Digest"]
        except urllib.error.URLError as exc:  # HTTPError is a subclass
            status = getattr(exc, "code", None)
            if status == 404:
                return None
            if attempt == 5 or (status is not None and status not in RETRY_STATUSES):
                raise
            print(f"::warning::{repo}:{ref}: {exc}; retrying in {2 ** attempt}s", file=sys.stderr)
            time.sleep(2 ** attempt)


def build_check(tag, base):
    """Whether IMAGE:tag needs building on base ("repo:tag"). Returns (build?, base digest)."""
    base_repo, base_ref = base.rsplit(":", 1)
    found = registry_manifest(base_repo, base_ref, "HEAD")
    if not found:
        sys.exit(f"base image {base} not found")
    base_digest = found[1]
    if FORCE:
        reason, build = "forced", True
    elif not (ours := registry_manifest(IMAGE_REPO, tag, "GET")):
        reason, build = "new tag", True
    elif (built_on := (ours[0].get("annotations") or {}).get(BASE_DIGEST_ANNOTATION)) != base_digest:
        reason, build = f"base image changed ({built_on or 'not recorded'} -> {base_digest})", True
    else:
        reason, build = "up to date", False
    print(f"{IMAGE_REPO}:{tag} on {base}: {reason}", file=sys.stderr)
    return build, base_digest


def write_matrix(entries):
    """Emit the build matrix (only the entries to build) and build=true/false for the workflow."""
    matrix = json.dumps({"include": entries})
    print(matrix)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a") as fh:
            fh.write(f"matrix={matrix}\nbuild={'true' if entries else 'false'}\n")


def main():
    lines = json.load(open("versions.json"))["php_lines"]
    lines.sort(key=lambda l: tuple(map(int, l.split("."))))

    available = []
    for line in lines:
        php_version = latest_php(line)
        if not php_version:
            print(f"::warning::no php {line}.*-fpm tag found on Docker Hub, skipping {line}", file=sys.stderr)
            continue
        available.append((line, php_version))

    if not available:
        sys.exit("no buildable PHP lines discovered")

    newest = available[-1][0]
    entries = []
    for line, php_version in available:
        base = f"library/php:{php_version}-fpm"
        build, base_digest = build_check(php_version, base)
        if not build:
            continue
        tags = [php_version, line]
        if line == newest:
            tags += [line.split(".")[0], "latest"]
        entries.append({
            "php_version": php_version,
            "base_name": f"docker.io/{base}",
            "base_digest": base_digest,
            "tags": ",".join(f"{IMAGE}:{t}" for t in tags),
        })

    write_matrix(entries)


if __name__ == "__main__":
    main()
