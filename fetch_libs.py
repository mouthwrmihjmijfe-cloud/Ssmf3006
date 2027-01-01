# Downloads the Debian libraries Chromium needs into ./libs (no root, no apt)
import glob, hashlib, io, lzma, os, platform, re, subprocess, tarfile, urllib.request

WANT = ("libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libatspi2.0-0 libcups2 libdrm2 "
        "libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 "
        "libpango-1.0-0 libcairo2 libasound2").split()
CORE = {"libc6", "libgcc-s1", "libstdc++6", "libc-bin", "debconf", "dpkg"}
MIRROR = "https://deb.debian.org/debian"

dist = platform.freedesktop_os_release()["VERSION_CODENAME"]
print("Debian:", dist)

def get(url):
    with urllib.request.urlopen(url, timeout=120) as r:
        return r.read()

def stanzas(text):
    for block in text.split("\n\n"):
        yield dict(re.findall(r"^([\w-]+): (.*)$", block, re.M))

index, provides = {}, {}
for p in stanzas(lzma.decompress(get(f"{MIRROR}/dists/{dist}/main/binary-amd64/Packages.xz")).decode()):
    if "Package" not in p:
        continue
    index[p["Package"]] = p
    for v in p.get("Provides", "").split(","):
        if v.strip():
            provides.setdefault(v.split()[0], p["Package"])

installed = set()
if os.path.exists("/var/lib/dpkg/status"):
    with open("/var/lib/dpkg/status", encoding="utf-8") as f:
        for p in stanzas(f.read()):
            if p.get("Status", "").endswith(" installed"):
                installed.add(p["Package"])

def resolve(name):
    for n in (name, name + "t64", provides.get(name)):
        if n in index:
            return n

queue, done = list(WANT), set()
while queue:
    name = resolve(queue.pop())
    if not name or name in done or name in installed or name in CORE:
        continue
    done.add(name)
    for dep in index[name].get("Depends", "").split(","):
        if dep.strip():
            queue.append(dep.split("|")[0].split()[0].split(":")[0])

os.makedirs("libs", exist_ok=True)
for name in sorted(done):
    deb = get(f"{MIRROR}/{index[name]['Filename']}")
    assert hashlib.sha256(deb).hexdigest() == index[name]["SHA256"], name
    pos = 8  # skip the "!<arch>\n" header
    while pos < len(deb):
        member = deb[pos:pos + 16].decode().strip().rstrip("/")
        size = int(deb[pos + 48:pos + 58])
        if member.startswith("data.tar"):
            with tarfile.open(fileobj=io.BytesIO(deb[pos + 60:pos + 60 + size])) as t:
                t.extractall("libs", filter="tar")
        pos += 60 + size + size % 2
    print("ok", name)

for exe in glob.glob("pw/chromium_headless_shell-*/*/chrome-headless-shell"):
    out = subprocess.run(["ldd", exe], capture_output=True, text=True).stdout
    print("MISSING:", [l.split()[0] for l in out.splitlines() if "not found" in l])
