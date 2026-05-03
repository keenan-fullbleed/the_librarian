# References

This standalone package does not vendor Fullbleed source or customer reference material.

If you want the librarian to inspect local Fullbleed scaffold templates and UI/accessibility examples, place a Fullbleed checkout here:

```text
references/fullbleed-official/
```

Alternatively set:

```powershell
$env:THE_LIBRARIAN_FULLBLEED_REFERENCE_DIR="C:\path\to\fullbleed-official"
```

The runtime can still use an installed `fullbleed` binary without this reference checkout, but scaffold bootstrapping and model context are better with local references available.
