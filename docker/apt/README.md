# Python package archive

`deadsnakes.asc` is the ASCII-armored public key for the existing deadsnakes Ubuntu PPA.

Fingerprint: `F23C5A6CF475977595C89F51BA6932366A755776`

Source: https://launchpad.net/~deadsnakes/+archive/ubuntu/ppa
Key download: https://keyserver.ubuntu.com/pks/lookup?op=get&search=0xF23C5A6CF475977595C89F51BA6932366A755776

Both Docker stages use the same Noble archive with a repository-specific `signed-by` keyring. This avoids the Launchpad metadata API dependency of `add-apt-repository`. APT still verifies repository signatures. No trust bypass or insecure repository option is used.
