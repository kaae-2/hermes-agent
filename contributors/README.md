# Contributor email → GitHub login mappings

Each new mapping has its own file so concurrent salvage PRs can add credits
without editing the same dictionary.

## Adding a mapping

One file per commit-author email, under `emails/`:

```bash
python3 scripts/add_contributor.py <email> <github-login>
# or by hand:
echo "<github-login>" > contributors/emails/<email>
```

- File **name** = the exact commit-author email (as shown by `git log --format='%ae'`).
- File **content** = the GitHub login on the first non-comment line.
  Lines starting with `#` are comments (use them for the PR reference).

Example — `contributors/emails/jane.doe@example.com`:

```
janedoe
# PR #12345 salvage (gateway: fix session key routing)
```

## Rules

- Keep `LEGACY_AUTHOR_MAP` in `scripts/release.py` frozen. The module merges
  those historical credits with this directory locally. Directory entries
  take precedence in `AUTHOR_MAP`.
- The PR history check recognizes `<id>+<login>@users.noreply.github.com`
  automatically. Bare `<login>@users.noreply.github.com` addresses need a mapping.
- Run `python3 scripts/audit_pr_attribution.py` to check your branch locally.
  It prints the commands to add missing mappings.
