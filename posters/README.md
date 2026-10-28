# Posters

Put event posters, venue adverts and newsletters saved as images here (`.jpg`, `.jpeg`, `.png`, `.webp`, `.gif`,
at most 3.75 MB each), then run:

```
python -m tg_pipeline poster --dry-run   # the images and the most they could cost
python -m tg_pipeline poster             # read them with the vision model; report in runs/<time>-poster/
```

Images in this folder are not version-controlled (see `../.gitignore`).
