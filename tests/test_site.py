"""The letter and the setup prompt are in the README and on t3os.dev. They must stay the same."""
import html
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text()
DOWNLOAD = re.search(r"^sh -c '.*git clone --branch edition https://github\.com/Apfelkringel/t3os\.git.*'$", README, re.M).group()
PAGE = (ROOT / "site/public/index.html").read_text()


def words(text):
    text = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", text).replace("\\-", "-")  # Markdown
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


class SiteTests(unittest.TestCase):
    def test_letter_is_the_one_in_the_readme(self):
        self.assertEqual(
            words(re.search(r"<main>(.*?)</main>", PAGE, re.S).group(1)),
            words(README.split("\n## ", 1)[1].split('\n# "The Slop Line"', 1)[0]),
        )

    def test_prompts_are_the_one_in_the_readme(self):
        prompt = re.search(r"```text\n(.*?)\n```", README, re.S).group(1)
        self.assertIn("https://github.com/Apfelkringel/t3os.git", prompt)
        self.assertIn("--branch edition", prompt)
        shown = re.search(r'<pre id="prompt">(.*?)</pre>', PAGE, re.S).group(1)
        self.assertEqual(html.unescape(shown), prompt)
        link = html.unescape(re.search(r'<a class="open" href="([^"]+)"', PAGE).group(1))
        self.assertEqual(link.split("?")[0], "https://app.t3.codes/new")
        self.assertEqual(parse_qs(urlsplit(link).query), {"prompt": [prompt]})
        self.assertNotIn("https://t3os.dev/", PAGE)
        self.assertIn("<title>Apfelkringel t3os fork (unofficial)</title>", PAGE)
        self.assertIn('<meta property="og:title" content="Apfelkringel t3os fork (unofficial)">', PAGE)
        self.assertIn('<meta property="og:description" content="Unofficial community fork of pingdotgg/t3os on the edition branch.">', PAGE)
        before_main = PAGE.split("<main>", 1)[0]
        aside = re.search(r'<aside\b([^>]*)class="fork-note"([^>]*)>(.*?)</aside>', before_main, re.S)
        self.assertIsNotNone(aside)
        aside_attrs = f"{aside.group(1)} {aside.group(2)}"
        hidden_re = r'(?:^|\s)(?:hidden\b|aria-hidden\s*=\s*"true")|display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:\.0+)?(?:\s*!\s*important)?(?:\s|;|"|$)'
        self.assertIsNone(re.search(hidden_re, aside_attrs, re.I))
        for css_block in re.findall(r'(?:\.fork-note|\.start)[^{]*\{([^}]*)\}', PAGE, re.S):
            self.assertIsNone(re.search(hidden_re, css_block, re.I))
        aside_text = words(aside.group(3))
        self.assertIn("Unofficial community fork", aside_text)
        self.assertIn("pingdotgg/t3os", aside_text)
        self.assertIn("Apfelkringel/t3os", aside_text)
        self.assertIn("branch edition", aside_text)
        self.assertNotIn("branch main", aside_text.lower())
        before_open = PAGE.split('<a class="open"', 1)[0]
        start_match = re.search(r'<section\b([^>]*)class="start"([^>]*)>(.*)$', before_open, re.S)
        self.assertIsNotNone(start_match)
        self.assertIsNone(re.search(hidden_re, f"{start_match.group(1)} {start_match.group(2)}", re.I))
        for p_attrs in re.findall(r'<p\b([^>]*)>', start_match.group(3), re.I):
            self.assertIsNone(re.search(hidden_re, p_attrs, re.I))
        start_text = words(start_match.group(3))
        self.assertIn("Unofficial fork (Apfelkringel/t3os, edition branch).", start_text)
        self.assertIn('href="https://github.com/Apfelkringel/t3os/tree/edition"', PAGE)
        self.assertNotIn("Apfelkringel/t3os/tree/main", PAGE)
        self.assertNotIn("--branch main", PAGE)

    def test_a_failed_download_can_be_tried_again(self):
        self.assertIn(f"\n{DOWNLOAD} && cd ~/t3os\n", (ROOT / "docs/setup-by-hand.md").read_text())
        for shell in filter(shutil.which, ("bash", "zsh", "fish")):
            for bad in ("exit 128", "mkdir -p \"$5\"; exit 128", "exit 0"):
                with self.subTest(shell=shell, bad=bad), tempfile.TemporaryDirectory(prefix="t3os's test ") as tmp:
                    home, fake_git = Path(tmp, "home"), Path(tmp, "git")
                    home.mkdir()

                    def run(script):
                        fake_git.write_text(f"#!/bin/sh\n{script}\n")
                        fake_git.chmod(0o755)
                        env = {"HOME": str(home), "PATH": f"{tmp}:{os.environ['PATH']}"}
                        return subprocess.run([shell, "-c", DOWNLOAD], capture_output=True, cwd=tmp, env=env).returncode

                    self.assertNotEqual(run(bad), 0)
                    self.assertFalse((home / "t3os").exists())
                    self.assertEqual(list(home.glob(".t3os.*")), [])

                    good = (
                        '[ "$1" = clone ] && [ "$2" = --branch ] && [ "$3" = edition ] && '
                        '[ "$4" = https://github.com/Apfelkringel/t3os.git ] || exit 99\n'
                        'mkdir -p "$5/setup" && printf "ok" >"$5/setup/PLAYBOOK.md"'
                    )
                    self.assertEqual(run(good), 0)
                    self.assertEqual(list(home.glob(".t3os.*")), [])
                    playbook = home / "t3os/setup/PLAYBOOK.md"
                    self.assertEqual(playbook.read_text(), "ok")

                    playbook.write_text("mine")
                    self.assertNotEqual(run(good), 0)
                    self.assertEqual(playbook.read_text(), "mine")
                    self.assertEqual(list(home.glob(".t3os.*")), [])

                    shutil.rmtree(home / "t3os")
                    (home / "t3os").mkdir()
                    self.assertNotEqual(run(good), 0)
                    self.assertEqual(list((home / "t3os").iterdir()), [])
                    self.assertEqual(list(home.glob(".t3os.*")), [])

    def test_files_on_the_page_exist(self):
        for path in re.findall(r'(?:href="|url\(|t3os\.dev)(/[\w./-]+\.\w+)', PAGE):
            self.assertTrue((ROOT / "site/public" / path[1:]).is_file(), path)


if __name__ == "__main__":
    unittest.main()
