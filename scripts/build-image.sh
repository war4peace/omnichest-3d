#!/usr/bin/env bash
# Builds the Docker image from the commit checked out and, with --push, sends
# it to the registry:
#
#     scripts/build-image.sh [--without-mac | --without-helpers] [--push]
#
# The tag is the branch's: on 0.1.8-experimental the image is
# omnichest-3d:0.1.8-experimental, which each slice's image replaces; at a
# release tag v0.1.8 it is 0.1.8 and latest; on any other branch it is
# omnichest-3d:local, which is not pushed.
#
# 1. The three helpers, built as scripts/build-helper.sh builds them, the
#    Mac's on the Mac. --without-mac leaves the Mac's out and needs no Mac;
#    --without-helpers leaves all three out and needs no Go. An image that is
#    pushed holds all three.
# 2. A context of its own: the commit's files (git archive) and the helpers.
# 3. The Dockerfile's test stage, the unit suite on the image's own Python
#    and programs; then the image.
# 4. With --push, a login with a token read from a file, kept in a Docker
#    configuration of its own and deleted after, and the push.
# 5. After the push, a clean-up: the images of the tool that have no tag
#    left, which are the ones this build replaced and its test image, and
#    Docker's whole build cache. They filled the disk before. The next build
#    starts from the base image again.
#
# The registry is in no file of the repository: IMAGE_REGISTRY names it, as
# host:port/account, IMAGE_REGISTRY_USER the account, and
# IMAGE_REGISTRY_TOKEN_FILE a file holding a token that can write packages. A
# registry served over plain HTTP has to be among the Docker daemon's
# insecure-registries.
set -euo pipefail
cd "$(dirname "$0")/.."
NAME="omnichest-3d"
# The Dockerfile's own title, by which the clean-up knows the tool's images.
TITLE="org.opencontainers.image.title=OmniChest 3D"

push=no
helpers=(windows linux darwin)
for option in "$@"; do
    case "$option" in
        --push) push=yes ;;
        --without-mac) helpers=(windows linux) ;;
        --without-helpers) helpers=() ;;
        *)
            echo "usage: scripts/build-image.sh [--without-mac | --without-helpers] [--push]" >&2
            exit 2
            ;;
    esac
done
if [ "$push" = yes ] && [ "${#helpers[@]}" -lt 3 ]; then
    echo "an image that is pushed holds all three helpers: build it without --without-mac and --without-helpers" >&2
    exit 2
fi
if [ "$push" = yes ]; then
    : "${IMAGE_REGISTRY:?names the registry to push to, as host:port/account}"
    : "${IMAGE_REGISTRY_USER:?names the account the token belongs to}"
    : "${IMAGE_REGISTRY_TOKEN_FILE:?names the file holding a token that can write packages}"
    if [ ! -r "$IMAGE_REGISTRY_TOKEN_FILE" ]; then
        echo "cannot read the token in $IMAGE_REGISTRY_TOKEN_FILE" >&2
        exit 1
    fi
fi

# An image is a commit's: what it was built from can be checked out again.
if ! git diff --quiet HEAD -- || [ -n "$(git ls-files --others --exclude-standard)" ]; then
    echo "the image is built from a commit: commit the changes first" >&2
    exit 1
fi
revision="$(git rev-parse --short=8 HEAD)"
branch="$(git branch --show-current)"
if [[ "$branch" =~ ^[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?-experimental$ ]]; then
    tags=("$branch")
elif release="$(git describe --tags --exact-match --match 'v[0-9]*' HEAD 2>/dev/null)"; then
    tags=("${release#v}" latest)
elif [ "$push" = no ]; then
    tags=(local)
else
    echo "an image is pushed from an experimental branch or a release tag; ${branch:-HEAD} at $revision is neither" >&2
    exit 1
fi

# The pages show the version of omnichest3d/version.py, so an image with a
# number has to hold the same number.
version="$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' omnichest3d/version.py)"
shown="${version/%.dev0/-experimental}"
if [ "${tags[0]}" != local ] && [ "${tags[0]}" != "$shown" ]; then
    echo "the image would be ${tags[0]}, and its pages would show $shown: correct omnichest3d/version.py" >&2
    exit 1
fi

if [ "${#helpers[@]}" = 3 ]; then
    echo "==> the helpers"
    scripts/build-helper.sh all
else
    for platform in "${helpers[@]}"; do
        echo "==> the helper for $platform"
        scripts/build-helper.sh "$platform"
    done
fi

context="$(mktemp -d)"
DOCKER_CONFIG_DIR=""
cleanup() {
    rm -rf "$context"
    if [ -n "$DOCKER_CONFIG_DIR" ]; then
        rm -rf "$DOCKER_CONFIG_DIR"
    fi
}
trap cleanup EXIT
git archive HEAD | tar -x -C "$context"
mkdir -p "$context/omnichest3d/webui/helper"
# Those asked for alone: an earlier build may have left the others here.
for platform in "${helpers[@]}"; do
    cp -an "omnichest3d/webui/helper/$platform" "$context/omnichest3d/webui/helper/"
done

build=(docker build --platform linux/amd64 --build-arg "VERSION=${tags[0]}" --build-arg "REVISION=$revision"
    --build-arg "HELPERS=${helpers[*]}")
echo "==> the unit suite on the image's runtime"
"${build[@]}" --target test --label "$TITLE" "$context"
echo "==> the image, ${tags[*]} at $revision"
named=()
for tag in "${tags[@]}"; do
    named+=(--tag "$NAME:$tag")
done
"${build[@]}" --target image "${named[@]}" "$context"

if [ "$push" = yes ]; then
    DOCKER_CONFIG_DIR="$(mktemp -d)"
    export DOCKER_CONFIG="$DOCKER_CONFIG_DIR"
    host="${IMAGE_REGISTRY%%/*}"
    docker login --username "$IMAGE_REGISTRY_USER" --password-stdin "$host" < "$IMAGE_REGISTRY_TOKEN_FILE"
    for tag in "${tags[@]}"; do
        docker tag "$NAME:$tag" "$IMAGE_REGISTRY/$NAME:$tag"
        docker push "$IMAGE_REGISTRY/$NAME:$tag"
    done
    docker logout "$host"
    # The push is done, so a clean-up that fails is said and no more.
    echo "==> the clean-up"
    docker image prune --force --filter "label=$TITLE" | tail -n 1 || echo "the replaced images were not removed" >&2
    docker builder prune --all --force | tail -n 1 || echo "the build cache was not emptied" >&2
fi
echo "built $NAME:${tags[*]} at $revision"
