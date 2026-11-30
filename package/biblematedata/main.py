import argparse, json, os, re, zipfile, time, requests, shutil
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.shortcuts import radiolist_dialog
from pathlib import Path

GITHUB_REPO = "eliranwong/biblematedata"
GITHUB_PODCAST_REPO = "eliranwong/biblematedata-podcast"
GITHUB_BRANCH = "main"
GITHUB_DATA_PREFIX = "biblemate/data/"


AUDIO_REPOS = {
    "ASV (American accent; verse-by-verse)": ("ASV", "eliranwong/MP3_AmericanStandardVersion_american", "default"),
    "BBE (British accent; verse-by-verse)": ("BBE", "eliranwong/MP3_BibleInBasicEnglish_british", "default"),
    "BHS5 (Hebrew; word-by-word)": ("BHS5", "eliranwong/MP3_BHS5_word-by-word", "default"),
    "BSB (American accent; verse-by-verse)": ("BSB", "eliranwong/MP3_BereanStudyBible_american", "default"),
    "BSB (British accent; verse-by-verse)": ("BSB", "eliranwong/MP3_BereanStudyBible_british", "default"),
    "CUV (Cantonese; verse-by-verse)": ("CUV", "eliranwong/MP3_ChineseUnionVersion_cantonese", "default"),
    "CUVs (Mandarin; verse-by-verse)": ("CUVs", "eliranwong/MP3_ChineseUnionVersion_mandarin", "default"),
    "ERV (British accent; verse-by-verse)": ("ERV", "eliranwong/MP3_EnglishRevisedVersion_british", "default"),
    "ISV (American accent; verse-by-verse)": ("ISV", "eliranwong/MP3_InternationalStandardVersion_american", "default"),
    "ISV (British accent; verse-by-verse)": ("ISV", "eliranwong/MP3_InternationalStandardVersion_british", "default"),
    "KJV (American accent; verse-by-verse)": ("KJV", "eliranwong/MP3_KingJamesVersion_american", "default"),
    "KJV (British accent; verse-by-verse)": ("KJV", "eliranwong/MP3_KingJamesVersion_british", "default"),
    "LEB (American accent; verse-by-verse)": ("LEB", "eliranwong/MP3_LexhamEnglishBible_american", "default"),
    "LEB (British accent; verse-by-verse)": ("LEB", "eliranwong/MP3_LexhamEnglishBible_british", "default"),
    "NET (American accent; verse-by-verse)": ("NET", "eliranwong/MP3_NewEnglishTranslation_american", "default"),
    "NET (British accent; verse-by-verse)": ("NET", "eliranwong/MP3_NewEnglishTranslation_british", "default"),
    "OGNT (Greek; word-by-word)": ("OGNT", "eliranwong/MP3_OpenGNT_word-by-word", "default"),
    "OHGB (Hebrew & Greek; fast; verse-by-verse)": ("OHGB", "eliranwong/MP3_OpenHebrewGreekBible_fast", "default"),
    "OHGB (Hebrew & Greek; slow; verse-by-verse)": ("OHGB", "eliranwong/MP3_OpenHebrewGreekBible_slow", "default"),
    "SBLGNT (Greek; fast; verse-by-verse)": ("SBLGNT", "eliranwong/MP3_SBLGNT_fast", "default"),
    "SBLGNT (Greek; slow; verse-by-verse)": ("SBLGNT", "eliranwong/MP3_SBLGNT_slow", "default"),
    "WEB (British accent; verse-by-verse)": ("WEB", "eliranwong/MP3_WebEnglishBible_british", "default"), 
    "WLC (Hebrew; fast; verse-by-verse)": ("WLC", "eliranwong/MP3_WLC_fast", "default"),
    "WLC (Hebrew; slow; verse-by-verse)": ("WLC", "eliranwong/MP3_WLC_slow", "default"),
}

_PART_RE = re.compile(r"^(.*\.zip)(?:\.part(\d+))?$")
MANIFEST_FILENAME = ".installed_manifest.json"


def _load_manifest(root_dir):
    """Load the local installed-file SHA manifest from root_dir."""
    manifest_path = os.path.join(root_dir, MANIFEST_FILENAME)
    if not os.path.isfile(manifest_path):
        return {}
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_manifest(root_dir, manifest):
    """Atomically persist the local installed-file SHA manifest into root_dir."""
    Path(root_dir).mkdir(parents=True, exist_ok=True)
    manifest_path = os.path.join(root_dir, MANIFEST_FILENAME)
    tmp_path = manifest_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
    os.replace(tmp_path, manifest_path)


def _resolve_update_action(local_exists, force, recorded_sig, remote_sig):
    """Decide whether to download, upgrade, seed-and-skip, or skip an entry."""
    if not local_exists or force:
        return "download"
    if recorded_sig is None:
        return "seed_skip"
    if recorded_sig != remote_sig:
        return "upgrade"
    return "skip"


def list_github_data_archives(repo=GITHUB_REPO, branch=GITHUB_BRANCH, prefix=GITHUB_DATA_PREFIX):
    """Fetch the file tree from GitHub and group .zip / .zip.partNNN blobs with SHAs by target path."""
    url = f"https://api.github.com/repos/{repo}/git/trees/{branch}?recursive=1"
    headers = {"User-Agent": "biblematedata"}
    resp = requests.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    grouped = defaultdict(list)
    for item in data.get("tree", []):
        if item.get("type") != "blob":
            continue
        blob_path = item.get("path", "")
        if not blob_path.startswith(prefix):
            continue
        rel_blob = blob_path[len(prefix):]
        m = _PART_RE.match(rel_blob)
        if not m:
            continue
        zip_rel = m.group(1)
        part_num = int(m.group(2)) if m.group(2) else 0
        grouped[zip_rel].append((part_num, blob_path, item.get("sha", "")))

    for zip_rel in grouped:
        grouped[zip_rel].sort(key=lambda x: x[0])
    return dict(sorted(grouped.items()))


def download_github_file(blob_path, dest_file, mode="wb", repo=GITHUB_REPO, branch=GITHUB_BRANCH, retries=3):
    """Stream-download a single raw file from GitHub with retries."""
    url = f"https://raw.githubusercontent.com/{repo}/{branch}/{blob_path}"
    for attempt in range(1, retries + 1):
        try:
            with requests.get(url, stream=True, timeout=60) as resp:
                resp.raise_for_status()
                with open(dest_file, mode) as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
            return
        except Exception as e:
            if attempt == retries:
                raise
            print(f"Attempt {attempt} failed for {blob_path}: {e}. Retrying...")
            time.sleep(3 * attempt)


def download_github_data(data_root=None, force=False):
    """Download and unzip database archives from GitHub into ~/biblemate/data, upgrading changed files."""
    if data_root is None:
        data_root = os.path.join(os.path.expanduser("~"), "biblemate", "data")
    Path(data_root).mkdir(parents=True, exist_ok=True)

    print(f"Fetching file list from https://github.com/{GITHUB_REPO} ...")
    archives = list_github_data_archives()
    total = len(archives)
    print(f"Found {total} data files.")

    manifest = _load_manifest(data_root)
    manifest_dirty = False

    try:
        for idx, (zip_rel, parts) in enumerate(archives.items(), 1):
            target_rel = zip_rel[:-4]  # strip .zip
            final_path = os.path.join(data_root, target_rel)
            target_folder = os.path.dirname(final_path)
            Path(target_folder).mkdir(parents=True, exist_ok=True)

            remote_sig = [sha for _, _, sha in parts]
            action = _resolve_update_action(
                os.path.exists(final_path), force, manifest.get(zip_rel), remote_sig
            )
            if action == "skip":
                print(f"[{idx}/{total}] {final_path} is up to date.")
                continue
            if action == "seed_skip":
                manifest[zip_rel] = remote_sig
                manifest_dirty = True
                print(f"[{idx}/{total}] {final_path} already exists (recorded version).")
                continue

            if os.path.exists(final_path):
                if os.path.isdir(final_path):
                    shutil.rmtree(final_path)
                else:
                    os.remove(final_path)

            tmp_zip = os.path.join(data_root, zip_rel)
            if os.path.isfile(tmp_zip):
                os.remove(tmp_zip)

            try:
                verb = "Upgrading" if action == "upgrade" else "Downloading"
                print(f"[{idx}/{total}] {verb} {target_rel} ...")
                for part_idx, (_, blob_path, _) in enumerate(parts):
                    mode = "wb" if part_idx == 0 else "ab"
                    download_github_file(blob_path, tmp_zip, mode=mode)
                with zipfile.ZipFile(tmp_zip, "r") as zip_ref:
                    zip_ref.extractall(target_folder)
                manifest[zip_rel] = remote_sig
                _save_manifest(data_root, manifest)
                manifest_dirty = False
            except Exception as e:
                print(f"Error downloading {target_rel}: {e}")
            finally:
                if os.path.isfile(tmp_zip):
                    os.remove(tmp_zip)
    finally:
        if manifest_dirty:
            _save_manifest(data_root, manifest)

def list_github_podcast_files(repo=GITHUB_PODCAST_REPO, branch=GITHUB_BRANCH):
    """Fetch the file list and blob SHAs from the podcast GitHub repository."""
    url = f"https://api.github.com/repos/{repo}/git/trees/{branch}?recursive=1"
    headers = {"User-Agent": "biblematedata"}
    resp = requests.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    files = []
    for item in data.get("tree", []):
        if item.get("type") != "blob":
            continue
        blob_path = item.get("path", "")
        if "/" not in blob_path:
            continue
        files.append((blob_path, item.get("sha", "")))
    return sorted(files)


def download_github_podcast(podcast_root=None, force=False, max_workers=4):
    """Download podcast files from GitHub into ~/biblemate/data/podcast, upgrading changed files."""
    if podcast_root is None:
        podcast_root = os.path.join(os.path.expanduser("~"), "biblemate", "data", "podcast")
    Path(podcast_root).mkdir(parents=True, exist_ok=True)

    print(f"Fetching podcast file list from https://github.com/{GITHUB_PODCAST_REPO} ...")
    files = list_github_podcast_files()
    total = len(files)
    print(f"Found {total} podcast files.")

    manifest = _load_manifest(podcast_root)
    manifest_dirty = False
    to_download = []
    skipped = 0

    for idx, (blob_path, remote_sha) in enumerate(files, 1):
        final_path = os.path.join(podcast_root, blob_path)
        Path(os.path.dirname(final_path)).mkdir(parents=True, exist_ok=True)
        action = _resolve_update_action(
            os.path.exists(final_path), force, manifest.get(blob_path), remote_sha
        )
        if action == "skip":
            skipped += 1
            continue
        if action == "seed_skip":
            manifest[blob_path] = remote_sha
            manifest_dirty = True
            skipped += 1
            continue
        to_download.append((idx, blob_path, final_path, remote_sha, action))

    if manifest_dirty:
        _save_manifest(podcast_root, manifest)
        manifest_dirty = False

    if skipped:
        print(f"Skipping {skipped} up-to-date/existing podcast files.")

    if not to_download:
        return

    def _fetch(item):
        idx, blob_path, final_path, remote_sha, action = item
        tmp_path = final_path + ".part"
        download_github_file(blob_path, tmp_path, mode="wb", repo=GITHUB_PODCAST_REPO)
        os.replace(tmp_path, final_path)
        return idx, blob_path, remote_sha, action

    try:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(_fetch, item): item for item in to_download}
            for future in as_completed(futures):
                idx, blob_path, _, remote_sha, action = futures[future]
                try:
                    future.result()
                    manifest[blob_path] = remote_sha
                    manifest_dirty = True
                    verb = "Upgraded" if action == "upgrade" else "Downloaded"
                    print(f"[{idx}/{total}] {verb} {blob_path}")
                except Exception as e:
                    print(f"Error downloading {blob_path}: {e}")
    finally:
        if manifest_dirty:
            _save_manifest(podcast_root, manifest)

def getValidOptions(options=[], descriptions=[], bold_descriptions=False, filter="", default="", title="Available Options", text="Select an item:"):
    if not options:
        return ""
    filter = filter.strip().lower()
    if descriptions:
        descriptionslower = [i.lower() for i in descriptions]
        values = [(option, HTML(f"<b>{descriptions[index]}</b>") if bold_descriptions else descriptions[index]) for index, option in enumerate(options) if (filter in option.lower() or filter in descriptionslower[index])]
    else:
        values = [(option, option) for option in options if filter in option.lower()]
    if not values:
        if descriptions:
            values = [(option, HTML(f"<b>{descriptions[index]}</b>") if bold_descriptions else descriptions[index]) for index, option in enumerate(options)]
        else:
            values = [(option, option) for option in options]
    result = radiolist_dialog(
        title=title,
        text=text,
        values=values,
        default=default if default and default in options else values[0][0],
    ).run()
    if result:
        print(result)
        return result
    return ""

def downloadbibleaudio(default=""):
    options = list(AUDIO_REPOS.keys())
    userInput = getValidOptions(options=options, title="Download Bible Audio", default=default, text="NET (American accent), OHGB (slow), BHS5, OGNT are downloaded by default. \nSelect below for a replacement or new download:")
    if not userInput:
        return False
    print(f"You selected '{userInput}'.")
    module, repo, *subfolder = AUDIO_REPOS[userInput]
    sub = subfolder[0] if subfolder else "default"
    downloadbibleaudioaction(module, repo, force=True, subfolder=sub)
    return True

def list_github_audio_archives(repo, branch=GITHUB_BRANCH):
    """Fetch the list of .zip files and their blob SHAs from an audio repository."""
    url = f"https://api.github.com/repos/{repo}/git/trees/{branch}?recursive=1"
    headers = {"User-Agent": "biblematedata"}
    resp = requests.get(url, headers=headers, timeout=30)
    actual_branch = branch
    if resp.status_code == 404 and branch != "master":
        alt_url = f"https://api.github.com/repos/{repo}/git/trees/master?recursive=1"
        alt_resp = requests.get(alt_url, headers=headers, timeout=30)
        if alt_resp.status_code == 200:
            resp = alt_resp
            actual_branch = "master"
    resp.raise_for_status()
    data = resp.json()

    zips = []
    for item in data.get("tree", []):
        if item.get("type") != "blob":
            continue
        blob_path = item.get("path", "")
        if blob_path.endswith(".zip"):
            zips.append((blob_path, item.get("sha", "")))
    return sorted(zips), actual_branch

def downloadbibleaudioaction(module, repo, force=False, subfolder="default", branch=GITHUB_BRANCH, audio_dir=None):
    if audio_dir is None:
        audioDir = os.path.join(os.path.expanduser("~"), "biblemate", "data", "audio", "bibles", module, subfolder)
    else:
        audioDir = audio_dir
    # remove old files if forcing a clean reinstall
    if os.path.isdir(audioDir) and force:
        shutil.rmtree(audioDir)
    Path(audioDir).mkdir(parents=True, exist_ok=True)
    audio_dir_has_files = any(name != MANIFEST_FILENAME for name in os.listdir(audioDir))
    manifest = _load_manifest(audioDir)
    manifest_dirty = False
    try:
        print(f"Fetching audio archive list from https://github.com/{repo} ...")
        archives, actual_branch = list_github_audio_archives(repo, branch=branch)
        total = len(archives)
        print(f"Found {total} audio archive files for `{module}`.")

        for idx, (blob_path, remote_sha) in enumerate(archives, 1):
            action = _resolve_update_action(
                audio_dir_has_files, force, manifest.get(blob_path), remote_sha
            )
            if action == "skip":
                continue
            if action == "seed_skip":
                manifest[blob_path] = remote_sha
                manifest_dirty = True
                continue

            tmp_zip = os.path.join(audioDir, os.path.basename(blob_path))
            if os.path.isfile(tmp_zip):
                os.remove(tmp_zip)
            try:
                verb = "Upgrading" if action == "upgrade" else "Downloading"
                print(f"[{idx}/{total}] {verb} {blob_path} ...")
                download_github_file(blob_path, tmp_zip, repo=repo, branch=actual_branch)
                print(f"[{idx}/{total}] Unpacking {blob_path} ...")
                with zipfile.ZipFile(tmp_zip, "r") as zip_ref:
                    zip_ref.extractall(audioDir)
                manifest[blob_path] = remote_sha
                _save_manifest(audioDir, manifest)
                manifest_dirty = False
            except Exception as e:
                print(f"Error processing {blob_path}: {e}")
            finally:
                if os.path.isfile(tmp_zip):
                    os.remove(tmp_zip)
        print(f"`{module}` audio installed!")
    except Exception as e:
        print(f"Error downloading `{module}` audio: {e}")
    finally:
        if manifest_dirty:
            _save_manifest(audioDir, manifest)

def setup_agentic_workspace(biblemate_root=None):
    """Download and unpack the BibleMate agentic workspace into ~/biblemate (overwriting existing files)."""
    if biblemate_root is None:
        biblemate_root = os.path.join(os.path.expanduser("~"), "biblemate")
    Path(biblemate_root).mkdir(parents=True, exist_ok=True)
    for folder in ("biblemate", "notes", "images", "export", "bibles"):
        Path(os.path.join(biblemate_root, folder)).mkdir(parents=True, exist_ok=True)

    tmp_zip = os.path.join(biblemate_root, "manual_setup.zip")
    if os.path.isfile(tmp_zip):
        os.remove(tmp_zip)

    try:
        print("Setting up BibleMate agentic workspace ...")
        download_github_file(
            "manual_setup.zip",
            tmp_zip,
            repo="eliranwong/antigravity-biblemate-workspace",
            branch="main",
        )
        with zipfile.ZipFile(tmp_zip, "r") as zip_ref:
            zip_ref.extractall(biblemate_root)
        print("BibleMate agentic workspace installed!")
    except Exception as e:
        print(f"Error setting up BibleMate agentic workspace: {e}")
    finally:
        if os.path.isfile(tmp_zip):
            os.remove(tmp_zip)


def setup_bible_audio():
    """Ensure the audio folder exists and download default and user-selected Bible audio."""
    audio_root = os.path.join(os.path.expanduser("~"), "biblemate", "data", "audio")
    Path(audio_root).mkdir(parents=True, exist_ok=True)
    for i in (
        "NET (American accent; verse-by-verse)",
        "OHGB (Hebrew & Greek; slow; verse-by-verse)",
        "BHS5 (Hebrew; word-by-word)",
        "OGNT (Greek; word-by-word)",
    ):
        module, repo, *subfolder = AUDIO_REPOS[i]
        sub = subfolder[0] if subfolder else "default"
        downloadbibleaudioaction(module, repo, subfolder=sub)
    # download more audio
    download_audio = True
    while download_audio:
        download_audio = downloadbibleaudio()


def main():
    parser = argparse.ArgumentParser(description="Download and set up BibleMate AI data.")
    parser.add_argument("--no-podcast", action="store_true", help="Skip downloading podcast files.")
    parser.add_argument("--no-audio", action="store_true", help="Skip downloading Bible audio files.")
    only_group = parser.add_mutually_exclusive_group()
    only_group.add_argument("--podcast-only", action="store_true", help="Only download podcast files.")
    only_group.add_argument("--audio-only", action="store_true", help="Only download Bible audio files.")
    only_group.add_argument("--workspace-only", action="store_true", help="Only set up the BibleMate agentic workspace.")
    args = parser.parse_args()

    if args.podcast_only:
        download_github_podcast()
        return
    if args.audio_only:
        setup_bible_audio()
        return
    if args.workspace_only:
        setup_agentic_workspace()
        return

    # download database files from GitHub
    download_github_data()
    # download podcast files from GitHub
    if not args.no_podcast:
        download_github_podcast()
    # setup custom folders
    for i in ("lexicons", "commentaries", "audio", "bibles", "books", "clauses"):
        target_folder = os.path.join(os.path.expanduser("~"), "biblemate", "data_custom", i)
        if not os.path.isdir(target_folder):
            Path(target_folder).mkdir(parents=True, exist_ok=True)
    # setup biblemate agentic workspace
    setup_agentic_workspace()

    # ensure audio folder exists
    audio_root = os.path.join(os.path.expanduser("~"), "biblemate", "data", "audio")
    Path(audio_root).mkdir(parents=True, exist_ok=True)
    # downloading default audio
    if not args.no_audio:
        setup_bible_audio()

if __name__ == "__main__":
    main()
