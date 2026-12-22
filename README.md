# pyvora-packs

Language packs for the **Pyvora** app (they are downloaded by the app, on demand, from its *Languages* screen).

* `packs.json` – the list the app reads (written by the workflows here).
* Releases – the pack files.
* `Actions → Publish C++ pack → Run workflow` – builds and publishes the C / C++ pack.

الحزم دي بتتنزّل من التطبيق نفسه (شاشة "اللغات") لما المستخدم يختار لغة.
* `Actions → Publish C++ libraries → Run workflow` – builds one small pack per C++ library (`cxx_libs.json`), tests them and lists them in `packs.json`. First run: tick `pin_hashes`.
