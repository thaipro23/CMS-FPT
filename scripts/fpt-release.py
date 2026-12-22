"""Build an isolated FPT image set on the current machine. Never deploy."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
LEARNING = ROOT.parent / "frontend-app-learning"
DASH = ROOT.parent / "CMS-AI"
PROFILES = {"build/server-test": "server-test", "build/production": "production"}
HARBOR = "harbor.poly.edu.vn/acms"
IMAGES = ("openedx", "mfe", "ai-server-backend", "ai-server-frontend")
PROD = dict(lms="cms.fpl.edu.vn", cms="scms.fpl.edu.vn", mfe="edx.cms.fpl.edu.vn",
            dash="dash-cms.fpl.edu.vn", api="dash-cms.fpl.edu.vn")
TEST = dict(lms="cms-test.poly.edu.vn", cms="scms-test.poly.edu.vn",
            mfe="app.cms-test.poly.edu.vn", dash="ai.cms-test.poly.edu.vn",
            api="api-ai.cms-test.poly.edu.vn")


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def run(*args, cwd=ROOT, capture=False):
    return subprocess.run(args, check=True, cwd=cwd, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def git(repo, *args):
    return run("git", *args, cwd=repo, capture=True).strip()


def sources():
    branch = git(ROOT, "branch", "--show-current")
    require(branch in PROFILES, "Check out build/server-test or build/production.")
    for folder in (ROOT, LEARNING, DASH, DASH / "backend", DASH / "frontend"):
        for env in folder.glob(".env*"):
            if env.is_file() and not git(folder, "ls-files", "--", env.name):
                raise SystemExit(f"Move private environment files outside the build context: {env}")
    shas = {}
    for repo in (ROOT, LEARNING, DASH):
        require(repo.is_dir() and Path(git(repo, "rev-parse", "--show-toplevel")).resolve() == repo,
                f"Missing dedicated checkout at {repo}")
        require(git(repo, "branch", "--show-current") == branch, f"{repo} must use {branch}")
        require(not git(repo, "status", "--porcelain", "--untracked-files=normal"),
                f"Use clean checkouts. Changes found at {repo}")
        shas[repo.name] = git(repo, "rev-parse", "HEAD")
    require(ROOT.name == "edx-platform", "Clone CMS-FPT into edx-platform")
    require(git(LEARNING, "rev-parse", "HEAD^{tree}") == "bdf635d0209cefec26979568db419063eb78fe2c",
            "Unreviewed Learning tree")
    return PROFILES[branch], shas


def hosts_for(profile):
    if profile == "production":
        return PROD.copy()
    h = {k: os.environ.get("FPT_TEST_" + k.upper(), v) for k, v in TEST.items()}
    for host in h.values():
        require(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+", host)
                and host not in set(PROD.values()) | {"app.cms.fpl.edu.vn"}, f"Unsafe test host {host}")
    return h


def save(path, obj):
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def render(work, hosts, refs, profile):
    tutor, plugins = work / "tutor", work / "plugins"
    tutor.mkdir()
    plugins.mkdir()
    os.environ.update(TUTOR_ROOT=str(tutor), TUTOR_PLUGINS_ROOT=str(plugins),
                      FPT_LEARNING_REPO=str(LEARNING), FPT_LEARNING_BRANCH="build/" + profile)
    allowed = [hosts[k] for k in ("lms", "cms", "mfe")]
    if profile == "production":
        allowed.append("app.cms.fpl.edu.vn")
    # Render a build-only root. No runtime credentials or live Tutor config are needed.
    cfg = dict(LMS_HOST=hosts["lms"], CMS_HOST=hosts["cms"], MFE_HOST=hosts["mfe"],
               ENABLE_HTTPS=True, FPT_MINIO_ENABLED=True, FPT_REPORT_PROXY_ENABLED=True,
               FPT_MINIO_ENDPOINT="https://build-only.invalid",
               DOCKER_IMAGE_OPENEDX=refs["openedx"], MFE_DOCKER_IMAGE=refs["mfe"],
               AI_CONNECTOR_SESSION_BRIDGE_ALLOWED_RETURN_HOSTS=hosts["dash"],
               AI_CONNECTOR_ALLOWED_DOWNLOAD_HOSTS=",".join(allowed),
               AI_QUIZ_RUNTIME_ALLOWED_ORIGINS=",".join("https://" + h for h in allowed + [hosts["dash"]]))
    save(tutor / "config.yml", cfg)
    run("bash", "scripts/fpt-verawood-upgrade.sh")
    for key in ("DOCKER_IMAGE_OPENEDX", "MFE_DOCKER_IMAGE", "LMS_HOST", "CMS_HOST", "MFE_HOST",
                "AI_QUIZ_RUNTIME_ALLOWED_ORIGINS", "AI_CONNECTOR_SESSION_BRIDGE_ALLOWED_RETURN_HOSTS"):
        require(run("tutor", "config", "printvalue", key, capture=True).strip() == cfg[key],
                f"Tutor override detected for {key}")
    runtime = (tutor / "env/plugins/mfe/build/mfe/env.config.jsx").read_text()
    for marker in ("fpt_presence_badge", "learning_header_actions.v1", "fpt_footer"):
        require(marker in runtime, f"Missing MFE customization {marker}")


def inspect(ref):
    image = json.loads(run("docker", "image", "inspect", ref, capture=True))[0]
    require((image["Os"], image["Architecture"]) == ("linux", "amd64"), f"Unexpected platform {ref}")
    return image


def build(profile, hosts, refs):
    run("bash", "scripts/fpt-ui-build.sh")
    os.environ.update(VERSION=(DASH / "VERSION").read_text().strip(),
                      REGISTRY=refs["openedx"].rsplit("/", 1)[0], PUSH="false",
                      BACKEND_IMAGE=refs["ai-server-backend"], FRONTEND_IMAGE=refs["ai-server-frontend"],
                      NEXT_PUBLIC_API_BASE_URL="https://" + hosts["api"],
                      NEXT_PUBLIC_OPENEDX_CMS_BASE_URL="https://" + hosts["cms"],
                      NEXT_PUBLIC_AUTO_CMS_SESSION_LOGIN="true", NEXT_PUBLIC_ENABLE_DIAGNOSTICS_UI="false",
                      FRONTEND_VALIDATE_IN_IMAGE="true",
                      NEXT_PUBLIC_APP_ENV="production" if profile == "production" else "test")
    run("bash", "scripts/build-k8s-images.sh", cwd=DASH)
    for image, check in (("ai-server-backend", "test ! -w /app/app && ! command -v gcc"),
                         ("ai-server-frontend", "test ! -w /app/server.js && ! command -v npm && ! command -v npx")):
        run("docker", "run", "--rm", "--network", "none", "--entrypoint", "sh",
            refs[image], "-c", 'test "$(id -u)" = 10001 && ' + check)
    run("bash", "scripts/ci-frontend-image-smoke.sh", refs["ai-server-frontend"], cwd=DASH)
    return {k: inspect(ref)["Id"] for k, ref in refs.items()}


def publish(state, directory):
    require(state["profile"] == "production", "Publishing disabled for test")
    refs = state["tags"]
    require(set(refs) == set(IMAGES), "Incomplete release")
    for name, tag in refs.items():
        require(tag == f"{HARBOR}/{name}:{state['version']}" and
                re.fullmatch(r"vw-[0-9a-f]{10}-[0-9a-f]{12}", state["version"]), "Unexpected tag")
        require(inspect(tag)["Id"] == state["ids"][name], f"Local tag changed: {tag}")
    digests = {}
    for name, tag in refs.items():
        log = run("docker", "push", tag, capture=True)
        match = re.search(r"\bdigest: (sha256:[0-9a-f]{64})\b", log)
        require(match, f"Missing pushed digest for {tag}")
        digest = tag.rsplit(":", 1)[0] + "@" + match[1]
        image = inspect(tag)
        require(image["Id"] == state["ids"][name] and digest in image["RepoDigests"],
                f"Digest mismatch for {tag}")
        run("docker", "buildx", "imagetools", "inspect", digest, capture=True)
        print(digest, flush=True)
        digests[name] = digest
    path = directory / (state["version"] + ".json")
    save(path, {**state, "digests": digests})
    print("Verified Harbor release:", path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "build", "publish"))
    action = parser.parse_args().action
    os.umask(0o077)
    profile, revisions = sources()
    hosts = hosts_for(profile)
    print(profile, revisions, hosts, flush=True)
    require(profile == "production" or action != "publish", "Publishing disabled for test")
    for key in list(os.environ):
        if key.startswith("TUTOR_") or key in ("FPT_UI_SKIP_LEARNING_GUARD", "FPT_UI_ALLOW_UNTESTED_BASELINE"):
            del os.environ[key]
    os.environ.update(DOCKER_DEFAULT_PLATFORM="linux/amd64", DOCKER_BUILDKIT="1")
    directory = Path.home() / ".local/share/fpt-build" / profile
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    current = directory / "built.json"
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if action == "publish":
            require(current.is_file(), "No verified production build. Run build first.")
            state = json.loads(current.read_text())
            require(state["source"] == revisions and state["hosts"] == hosts, "Rebuild this revision first")
            publish(state, directory)
            return
        version = "vw-" + revisions["edx-platform"][:10] + "-" + uuid.uuid4().hex[:12]
        base = HARBOR if profile == "production" else "fpt-local"
        refs = {name: f"{base}/{name}:{version}" for name in IMAGES}
        if action == "build":
            current.unlink(missing_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as work:
            render(Path(work), hosts, refs, profile)
            if action == "prepare":
                print("Render checks passed. No images built.")
                return
            ids = build(profile, hosts, refs)
            require(sources() == (profile, revisions), "Source changed during build")
            save(current, dict(source=revisions, profile=profile, hosts=hosts,
                               tags=refs, version=version, ids=ids))
            print("Verified local images:", current, refs)


if __name__ == "__main__":
    main()
