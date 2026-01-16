#!/usr/bin/env python3
# Copyright OpenSearch Contributors
# SPDX-License-Identifier: Apache-2.0
#
# The OpenSearch Contributors require contributions made to
# this file be licensed under the Apache-2.0 license or a
# compatible open source license.

import logging
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import List, Optional

from build_workflow.build_args import BuildArgs
from build_workflow.build_incremental import BuildIncremental
from build_workflow.build_recorder import BuildRecorder
from build_workflow.build_target import BuildTarget
from build_workflow.builders import Builders
from manifests.build_manifest import BuildManifest
from manifests.input_manifest import InputManifest
from paths.build_output_dir import BuildOutputDir
from system import console
from system.temporary_directory import TemporaryDirectory


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_int(name: str, default: int) -> int:
    val = os.getenv(name)
    if val is None:
        return default
    try:
        return int(val)
    except ValueError:
        logging.warning("Invalid int for %s=%r, using %s", name, val, default)
        return default


def _env_str(name: str, default: str) -> str:
    return os.getenv(name, default)


def _run_cmd(cmd: List[str], cwd: str, env: dict, label: str) -> None:
    logging.info("Running (%s): %s", label, " ".join(cmd))
    p = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if p.returncode != 0:
        logging.error("Command failed (%s) [exit=%s]. Output:\n%s", label, p.returncode, p.stdout)
        raise RuntimeError(f"Command failed ({label}): {' '.join(cmd)}")
    logging.debug("Command output (%s):\n%s", label, p.stdout)


def _warmup_task_sets() -> List[List[str]]:
    """
    Phase 1: pulls plugin management + build logic + test deps
    Phase 2: broad dependency resolution (best-effort)
    buildSrc:build does pull/build buildSrc plugins and any build logic dependencies.
    help also forces Gradle to configure the build, which often triggers plugin resolution (but not always all plugins).
    if a plugin is only used in some subproject that isn’t configured by these tasks, it might not be resolved.
    testClasses pulls test-scoped deps for projects that have it.
    """
    return [
        ["help", ":buildSrc:build", "testClasses"],
        ["resolveAllDependencies"],
    ]


def _find_gradle_repo_root(work_dir: str, component_name: str) -> Optional[str]:
    """
    Find the checkout directory for the component by searching under work_dir
    for a directory containing `gradlew'. Prefer expected names; fallback to bounded walk.
    """
    base = Path(work_dir)

    candidates = [
        base / component_name,
        base / component_name.lower(),
        base / component_name.replace(" ", "-"),
        base / component_name.replace(" ", "_"),
    ]
    for c in candidates:
        if (c / "gradlew").exists():
            return str(c)

    def _norm(s: str) -> str:
        return s.lower().replace(" ", "").replace("-", "").replace("_", "")

    target = _norm(component_name)
    narrowed_roots: List[Path] = []
    for p in base.iterdir():
        if p.is_dir() and _norm(p.name).startswith(target):
            narrowed_roots.append(p)

    search_roots = narrowed_roots if narrowed_roots else [base]

    max_depth = 3
    for search_root in search_roots:
        for root, dirs, files in os.walk(str(search_root)):
            rel = os.path.relpath(root, str(search_root))
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            if depth > max_depth:
                dirs[:] = []
                continue
            if "gradlew" in files:
                return root

    return None


def warm_gradle_cache(work_dir: str, component_name: str) -> None:
    """
    Warm Gradle cache for a checked out component (best-effort).

    Enable:
      OPENSEARCH_BUILD_GRADLE_WARMUP=1
      Run the build with warmup_task_sets.

    Optional tuning:
      GRADLE_USER_HOME=/path/to/cache
      GRADLE_MAX_WORKERS=1
      GRADLE_JVMARGS="-Xms256m -Xmx2g"
      GRADLE_OFFLINE=1

    Notes:
      - Avoids cross-platform/bundled-JDK resolution and packaging checks.
      - Avoids BWC dependency warmups by default (they require JAVA17_HOME).
      - Warmup failures never block the build.
    """
    if not _env_bool("OPENSEARCH_BUILD_GRADLE_WARMUP", default=False):
        return

    try:
        repo_root = _find_gradle_repo_root(work_dir, component_name)
        if not repo_root:
            logging.info("Gradle warmup: %s has no gradlew under %s; skipping.", component_name, work_dir)
            return

        gradlew = os.path.join(repo_root, "gradlew")
        if not os.path.exists(gradlew):
            logging.info("Gradle warmup: no gradlew for %s at %s; skipping.", component_name, repo_root)
            return

        # Ensure executable bit
        try:
            os.chmod(gradlew, os.stat(gradlew).st_mode | 0o111)
        except OSError:
            pass

        env = os.environ.copy()
        gradle_user_home = os.getenv("GRADLE_USER_HOME")
        if gradle_user_home:
            env["GRADLE_USER_HOME"] = gradle_user_home

        max_workers = _env_int("GRADLE_MAX_WORKERS", 1)
        jvmargs = _env_str("GRADLE_JVMARGS", "-Xms256m -Xmx2g")
        offline = _env_bool("GRADLE_OFFLINE", default=False)

        task_sets = _warmup_task_sets()

        # Linux-first excludes
        common_excludes = [
            "-x", "test",
            "-x", "integTest",
            # avoid cross-platform/bundled-JDK resolution
            "-x", ":distribution:archives:resolveAllDependencies",
            "-x", ":distribution:packages:resolveAllDependencies",
            "-x", ":qa:os:resolveAllDependencies",
            # avoid BWC warmups (require JAVA17_HOME)
            "-x", ":distribution:bwc:resolveAllDependencies",
            "-x", ":distribution:bwc:bugfix:resolveAllBwcDependencies",
            "-x", ":distribution:bwc:minor:resolveAllBwcDependencies",
            "-x", ":distribution:bwc:maintenance:resolveAllBwcDependencies",
            "-x", ":distribution:bwc:staged:resolveAllBwcDependencies",
        ]

        for tasks in task_sets:
            cmd: List[str] = [
                gradlew,
                "--no-daemon",
                "--stacktrace",
                f"--max-workers={max_workers}",
                f"-Dorg.gradle.jvmargs={jvmargs}",
            ]
            if offline:
                cmd.append("--offline")

            cmd.extend(tasks)
            cmd.extend(common_excludes)

            try:
                _run_cmd(
                    cmd,
                    cwd=repo_root,
                    env=env,
                    label=f"gradle-warmup:{component_name}:{' '.join(tasks)}",
                )
            except Exception as e:
                logging.warning(
                    "Gradle warmup phase failed for %s (tasks=%s): %s (continuing)",
                    component_name,
                    tasks,
                    e,
                )
                continue

    except Exception as e:
        # Absolute last-resort: NEVER block the build due to warmup.
        logging.warning("Gradle warmup crashed for %s: %s (continuing)", component_name, e)
        return


def main() -> int:
    args = BuildArgs()
    console.configure(level=args.logging_level)
    manifest = InputManifest.from_file(args.manifest)
    build_manifest = None
    components = args.components
    failed_plugins = []

    if args.ref_manifest:
        manifest = manifest.stable()
        if os.path.exists(args.ref_manifest):
            if manifest == InputManifest.from_path(args.ref_manifest):
                logging.info(f"No changes since {args.ref_manifest}")
            else:
                logging.info(f"Updating {args.ref_manifest}")
                manifest.to_file(args.ref_manifest)
        else:
            logging.info(f"Creating {args.ref_manifest}")
            manifest.to_file(args.ref_manifest)
        return 0

    output_dir = BuildOutputDir(manifest.build.filename, args.distribution).dir

    if args.incremental:
        buildIncremental = BuildIncremental(manifest, args.distribution, args.platform)
        list_of_updated_plugins = buildIncremental.commits_diff(manifest)
        components = buildIncremental.rebuild_plugins(list_of_updated_plugins, manifest)

        build_manifest_path = os.path.join(args.distribution, "builds", manifest.build.filename, "manifest.yml")
        if not os.path.exists(build_manifest_path):
            logging.error(f"Previous build manifest missing at path: {build_manifest_path}")
        build_manifest = BuildManifest.from_path(build_manifest_path)

        if not components:
            logging.info("No commit difference found between any components. Skipping the build.")
            build_manifest.build.id = os.getenv("BUILD_NUMBER") or uuid.uuid4().hex
            build_manifest.to_file(build_manifest_path)
            logging.info(f"Updating the build ID in the build manifest to {build_manifest.build.id}.")
            return 0

        logging.info(f"Plugins for incremental build: {components}")

    with TemporaryDirectory(keep=args.keep, chdir=True) as work_dir:
        logging.info(f"Building in {work_dir.name}")

        target = BuildTarget(
            name=manifest.build.name,
            version=manifest.build.version,
            qualifier=manifest.build.qualifier,
            patches=manifest.build.patches,
            snapshot=args.snapshot if args.snapshot is not None else manifest.build.snapshot,
            output_dir=output_dir,
            distribution=args.distribution,
            platform=args.platform or manifest.build.platform,
            architecture=args.architecture or manifest.build.architecture,
        )

        build_recorder = BuildRecorder(target, build_manifest) if args.incremental else BuildRecorder(target)

        logging.info(f"Building {manifest.build.name} ({target.architecture}) into {target.output_dir}")

        for component in manifest.components.select(focus=components, platform=target.platform):
            logging.info(f"Building {component.name}")

            builder = Builders.builder_from(component, target)
            try:
                builder.checkout(work_dir.name)

                # Optional warmup (best-effort; never blocks build)
                warm_gradle_cache(work_dir.name, component.name)

                builder.build(build_recorder)
                builder.export_artifacts(build_recorder)
                logging.info(f"Successfully built {component.name}")
            except Exception as e:
                logging.error(f"ERROR: {e}")
                logging.error(f"Error building {component.name}, retry with: {args.component_command(component.name)}")
                if args.continue_on_error and component.name not in ['OpenSearch', 'job-scheduler', 'common-utils', 'OpenSearch-Dashboards']:
                    failed_plugins.append(component.name)
                    continue
                else:
                    raise

        build_recorder.write_manifest()

    if failed_plugins:
        logging.error(f"Failed plugins are {failed_plugins}")
    logging.info("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
