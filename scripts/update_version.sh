#!/bin/bash
set -e

# Extract version from tag (strip a leading "v" if present)
VERSION="${1#v}"
echo "Updating version to: $VERSION"

# Replace version in pyproject.toml (the single source of packaging metadata)
sed -i "s/^version = \"[^\"]*\"/version = \"${VERSION}\"/" pyproject.toml
grep '^version' pyproject.toml
