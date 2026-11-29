#!/bin/bash
set -euo pipefail

if [[ $# != 1 || ! $1 =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
  printf '%s\n' 'Uso: packaging/deb/build-deb.sh <versão X.Y.Z>' >&2
  exit 2
fi

version=$1
packaging_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd -- "$packaging_dir/../.." && pwd)
dist="$repo/dist"
payload="$dist/pia-update-$version.tar.gz"
if [[ ! -f $payload ]]; then
  printf 'Para empacotar a PIA, use o payload de release %s.\n' "$payload" >&2
  exit 1
fi

# WSL checkouts on a Windows volume cannot represent Debian control permissions.
work=$(mktemp -d "${TMPDIR:-/tmp}/pia-deb.XXXXXX")
output=
trap 'rm -rf -- "$work"; if [[ -n $output ]]; then rm -f -- "$output"; fi' EXIT
package="$work/package"
base="$package/usr/share/pia"
install -d -m 0755 "$package/DEBIAN" "$base/seed" "$base/tools"

python3 "$packaging_dir/extract-payload.py" "$payload" "$base/seed" "$version"
install -Dm0755 "$packaging_dir/pia" "$package/usr/bin/pia"
install -Dm0644 "$packaging_dir/pia.desktop" "$package/usr/share/applications/pia.desktop"
install -Dm0644 "$repo/src/images/pia.png" "$package/usr/share/pixmaps/pia.png"
install -Dm0644 "$packaging_dir/uv.LICENSE-MIT" "$package/usr/share/doc/pia/uv.LICENSE-MIT"
install -m 0644 "$base/seed/packaging/bootstrap.py" "$base/bootstrap.py"
install -m 0755 "$packaging_dir/DEBIAN/postinst" "$packaging_dir/DEBIAN/prerm" "$package/DEBIAN/"
sed "s/@VERSION@/$version/" "$packaging_dir/DEBIAN/control" > "$package/DEBIAN/control"
chmod 0644 "$package/DEBIAN/control"

# The same pinned digest is checked for downloaded and cached archives.
uv_version=0.13.10
uv_target=uv-x86_64-unknown-linux-gnu
uv_sha256=bf65ac1a0af10f92c522d91ac096c7c0a39657647b155577e7836c2cbbb4526c
uv_archive="$work/$uv_target.tar.gz"
if [[ -n ${PIA_DEB_UV_ARCHIVE:-} ]]; then
  cp -- "$PIA_DEB_UV_ARCHIVE" "$uv_archive"
else
  curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --tlsv1.2 --connect-timeout 15 --max-time 180 --retry 2 \
    --output "$uv_archive" "https://github.com/astral-sh/uv/releases/download/$uv_version/$uv_target.tar.gz"
fi
actual_sha256=$(sha256sum < "$uv_archive")
if [[ ${actual_sha256%% *} != "$uv_sha256" ]]; then
  printf '%s\n' 'SHA-256 do arquivo do uv inválido.' >&2
  exit 1
fi
tar -xOzf "$uv_archive" "$uv_target/uv" > "$base/tools/uv"
chmod 0755 "$base/tools/uv"

filename="pia_${version}_amd64.deb"
dpkg-deb --root-owner-group --build "$package" "$work/$filename"
# Publish on the destination filesystem only after the complete copy succeeds.
output=$(mktemp "$dist/.$filename.XXXXXX")
install -m 0644 "$work/$filename" "$output"
mv -fT -- "$output" "$dist/$filename"
