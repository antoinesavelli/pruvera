# Commit map

The repo was first published on 2026-10-08, as a filtered mirror. On 2026-10-26 this repo's own history was rewritten
(private paths, fixtures, results and the old author address removed) and pushed in the mirror's place. Every commit
hash changed. `COMMIT_MAP.tsv` maps the old full hash of each
surviving commit to its new one; a hash in an older plan, `docs/STATUS.md` or a registered study that is not in
the map belongs to a commit that touched only paths that are not published, and has no counterpart here.

```
awk -F'\t' -v h=<old-hash-prefix> 'index($1,h)==1 {print $2}' docs/COMMIT_MAP.tsv
```

On 2026-11-03 the published line was rewritten again (`docs/DECISIONS.md` row 13), so a hash published before then, here or
elsewhere, does not resolve on it. That map is kept locally. Local checkouts keep the old hashes.
