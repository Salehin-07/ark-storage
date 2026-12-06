/* Settings dialog: every option the server supports, grouped, with one consistent save bar. */
(function () {
  "use strict";
  const { h, icon, toast, modal, ask, api, fmtBytes } = window.UI;

  async function open(startTab, hooks) {
    hooks = hooks || {};
    let settings, status;
    try {
      [settings, status] = await Promise.all([api("/api/settings"), api("/api/status")]);
    } catch (e) { toast(e.message, "bad"); return; }
    let S = settings.settings;
    const drafts = {};
    const body = h("div", { style: { minHeight: "300px" } });
    const saveBtn = h("button", { class: "btn primary", type: "button", disabled: true, onclick: save }, "Save changes");
    const dirtyNote = h("span", { class: "muted", style: { marginRight: "auto" } });
    const footExtra = h("div", { style: { display: "flex", alignItems: "center", gap: "10px", flex: 1, minWidth: "180px" } }, dirtyNote, saveBtn);
    let tab = startTab || (status.problems && status.problems.length ? "repo" : "repo");

    const TABS = [["repo", "Repository"], ["enc", "Encryption"], ["perf", "Performance"], ["beh", "Behavior"], ["s3", "S3"], ["acct", "Account"], ["maint", "Maintenance"], ["about", "About"]];
    const nav = h("div", { class: "set-nav", role: "tablist" });
    const val = (k) => (k in drafts ? drafts[k] : S[k].value);
    const setDraft = (k, v) => {
      const orig = S[k].secret ? "" : S[k].value;
      if (v === orig && !S[k].secret) delete drafts[k]; else if (S[k].secret && v === "") delete drafts[k]; else drafts[k] = v;
      const n = Object.keys(drafts).length;
      saveBtn.disabled = !n;
      dirtyNote.textContent = n ? `${n} unsaved change${n > 1 ? "s" : ""}` : "";
    };

    const src = (k) => h("span", { class: "badge", style: { marginLeft: "6px", verticalAlign: "middle" } }, S[k].source === "settings" ? "saved here" : S[k].source === "env" ? "from environment" : "default");
    function row(k, label, hint, control, full) {
      return h("div", { class: "sr" },
        h("div", { class: "lbl" }, label, k ? src(k) : null, hint ? h("small", null, hint) : null),
        h("div", { class: "ctl" + (full ? " full" : "") }, control));
    }
    const text = (k, o) => { o = o || {}; const i = h("input", { class: "inp", type: o.type || "text", value: val(k) || "", placeholder: o.placeholder || "", spellcheck: false, autocapitalize: "none", autocomplete: "off", oninput: () => setDraft(k, i.value) }); return i; };
    const num = (k) => { const i = h("input", { class: "inp", type: "number", min: S[k].min, max: S[k].max, value: val(k), inputMode: "numeric", oninput: () => setDraft(k, i.value === "" ? "" : Number(i.value)) }); return i; };
    const sw = (k) => { const i = h("input", { type: "checkbox", checked: !!val(k), role: "switch", onchange: () => setDraft(k, i.checked) }); return h("label", { class: "switch" }, i, h("span", { class: "track" })); };
    const seg = (k) => { const w = h("div", { class: "seg" }); const draw = () => { w.replaceChildren(...S[k].choices.map((c) => h("button", { type: "button", class: val(k) === c ? "on" : "", onclick: () => { setDraft(k, c); draw(); } }, c[0].toUpperCase() + c.slice(1)))); }; draw(); return w; };
    const secret = (k, ph) => {
      const i = h("input", { class: "inp", type: "password", autocomplete: "new-password", placeholder: S[k].set ? "•••••••• (saved — type to replace)" : ph, oninput: () => setDraft(k, i.value) });
      return i;
    };

    function card(title, hint, ...rows) { return h("section", { class: "card" }, h("h3", null, title), hint ? h("div", { class: "hint" }, hint) : null, ...rows); }
    const btn = (label, fn, cls, ic) => { const b = h("button", { class: "btn " + (cls || ""), type: "button", onclick: async () => { b.disabled = true; try { await fn(); } catch (e) { toast(e.message, "bad"); } finally { b.disabled = false; } } }, ic ? icon(ic) : null, label); return b; };

    const views = {
      repo() {
        const result = h("div", { class: "hint", style: { marginTop: "8px" } });
        const warn = status.private === false ? h("div", { class: "card", style: { borderColor: "var(--warn)" } }, h("b", null, "This repository is public. "), "Anyone on the internet can read plain (unencrypted) files stored in it. Make it private on GitHub, or turn on encryption.") : null;
        return h("div", null, warn,
          card("GitHub repository", "Only these two are required. They normally come from the ARK_REPO_URL and ARK_GITHUB_TOKEN environment variables; anything you enter here wins over the environment.",
            row("repo_url", "Repository", "owner/repo or the full URL", text("repo_url", { placeholder: "https://github.com/you/your-storage" })),
            row("token", "Access token", "A fine-grained token with Contents: read & write on this one repository.", secret("token", "github_pat_…")),
            row("branch", "Storage branch", "Files live on their own branch so they never mix with code. It is created automatically.", text("branch", { placeholder: "ark-data" })),
            h("div", { style: { marginTop: "10px" } }, btn("Save & test connection", async () => { await save(); const r = await api("/api/settings/test", { method: "POST", body: {} }); result.textContent = `${r.message} (${r.repo}, ${r.private ? "private" : "PUBLIC"}${r.can_push ? "" : ", read-only token!"})`; result.style.color = r.can_push ? "var(--ok)" : "var(--danger)"; if (hooks.reload) hooks.reload(); }, "", "refresh"), result)),
          card("Commit identity", "Name and email recorded on commits made by Ark Storage.",
            row("commit_name", "Name", "", text("commit_name")), row("commit_email", "Email", "", text("commit_email"))));
      },
      enc() {
        const c = status.crypto || {};
        const st = h("div", { class: "kv" }, h("dt", null, "New uploads"), h("dd", null, c.enabled ? "encrypted" : "stored as plain files"),
          h("dt", null, "Passphrase"), h("dd", null, c.passphrase_set ? "set" : "not set"), h("dt", null, "Repository"), h("dd", null, c.initialised ? "encryption initialised" : "not initialised yet"));
        return h("div", null,
          card("Encryption", "AES-256-GCM, applied before anything leaves this server. GitHub only ever sees ciphertext. File and folder names stay visible; contents and sizes of pieces do not.",
            row("encrypt", "Encrypt new files", "Existing files are not touched unless you convert them below.", sw("encrypt")),
            row("passphrase", "Passphrase", "Write-only: never shown again. Lose it and encrypted files cannot be recovered — nobody can reset it, including GitHub.", secret("passphrase", "Choose a long passphrase")),
            h("div", { style: { marginTop: "12px" } }, st)),
          card("Convert existing files", "Runs in the background, in batches. Old versions remain in the repository's git history until you compact it (Maintenance).",
            h("div", { style: { display: "flex", gap: "8px", flexWrap: "wrap" } },
              btn("Encrypt all files", async () => { if (await ask("Encrypt every file?", "All plain files will be re-stored encrypted. This can take a while for large libraries.", { ok: "Encrypt all" })) { await api("/api/admin/convert", { method: "POST", body: { encrypted: true } }); toast("Started — follow it in Transfers"); hooks.jobs && hooks.jobs(); } }, "", "lock"),
              btn("Decrypt all files", async () => { if (await ask("Decrypt every file?", "All files will be stored as plain data in the repository" + (status.private === false ? " — and this repository is PUBLIC." : "."), { ok: "Decrypt all", danger: true })) { await api("/api/admin/convert", { method: "POST", body: { encrypted: false } }); toast("Started — follow it in Transfers"); hooks.jobs && hooks.jobs(); } }, "danger"),
              btn("Reset encryption setup", async () => { if (await ask("Reset encryption setup?", "Only possible when no file is encrypted. Lets you pick a new passphrase.", { ok: "Reset" })) { await api("/api/admin/reset-crypto", { method: "POST", body: {} }); toast("Encryption setup reset"); } }, "ghost")))); 
      },
      perf() {
        return card("Performance & limits", "Defaults suit most setups. Pieces must stay under GitHub's 100 MB per-file limit.",
          row("chunk_mb", "Piece size (MB)", "Files larger than this are split into pieces and joined again on download. 1–95.", num("chunk_mb")),
          row("stage_mb", "Push batch (MB)", "While uploading, data is pushed to GitHub in batches of about this size so the server never holds a whole file. Lower = less disk and RAM needed, higher = fewer pushes.", num("stage_mb")),
          row("cache_mb", "Download cache (MB)", "Recently opened pieces are kept on this server's disk so repeat views are instant.", num("cache_mb")),
          row("max_upload_mb", "Upload limit per file (MB)", "0 = no limit. Files stream to GitHub while they upload, so the server only needs a few hundred MB of free disk, however big the file.", num("max_upload_mb")),
          row("refresh_seconds", "Re-check GitHub every (s)", "How long a folder listing is trusted before asking GitHub for changes. 0 = every time.", num("refresh_seconds")));
      },
      beh() {
        return card("Behavior", null,
          row("trash", "Use the trash", "Deleted items can be restored. Turn off to delete permanently right away.", sw("trash")),
          row("show_hidden", "Show hidden files", "Names that start with a dot.", sw("show_hidden")),
          row("share_hours", "Share links last (hours)", "Default lifetime of a link made with Share.", num("share_hours")),
          row("theme", "Theme", "", seg("theme")),
          row("session_hours", "Stay signed in (hours)", "Applies after the server restarts.", num("session_hours")));
      },
      s3() {
        const box = h("div", null, h("p", { class: "hint" }, "Loading…"));
        const copy = async (t) => { try { await navigator.clipboard.writeText(t); toast("Copied"); } catch (e) { toast("Copy failed — select the text instead", "bad"); } };
        const pre = (t) => h("pre", { class: "mono", style: { whiteSpace: "pre-wrap", wordBreak: "break-all", margin: "6px 0", padding: "8px", border: "1px solid var(--line, #8884)", borderRadius: "8px", fontSize: "12px" } }, t);
        async function draw() {
          let d;
          try { d = await api("/api/s3"); } catch (e) { box.replaceChildren(h("p", { class: "err" }, e.message)); return; }
          d.keys = d.keys || []; d.buckets = d.buckets || [];
          const ep = d.endpoint || location.origin, rg = d.region || "us-east-1";
          const label = h("input", { class: "inp", placeholder: "Label, e.g. backup laptop", maxLength: 80 });
          const scope = h("input", { class: "inp", placeholder: "All buckets (or: photos, backups)", spellcheck: false, autocapitalize: "none" });
          const ro = h("input", { type: "checkbox" });
          const fresh = h("div");
          const list = d.keys.length ? d.keys.map((k) => h("div", { class: "sr" },
            h("div", { class: "lbl" }, h("span", { class: "mono" }, k.id), k.label ? h("small", null, k.label) : null,
              h("small", null, [k.readonly ? "read-only" : "read & write", k.buckets.length ? "buckets: " + k.buckets.join(", ") : "all buckets", k.env ? "set by environment" : ""].filter(Boolean).join(" · "))),
            h("div", { class: "ctl" }, k.env ? h("span", { class: "muted" }, "remove it in the environment") : btn("Delete", async () => {
              if (await ask("Delete this access key?", "Anything using " + k.id + " stops working immediately.", { ok: "Delete", danger: true })) { await api("/api/s3/keys/" + encodeURIComponent(k.id), { method: "DELETE" }); toast("Key deleted"); draw(); }
            }, "danger")))) : [h("div", { class: "hint" }, "No access keys yet.")];
          box.replaceChildren(
            card("S3-compatible API", "Use Ark Storage as an S3 bucket from the AWS CLI, rclone, boto3, Cyberduck, backup tools and anything else that speaks S3. Each top-level folder is a bucket; objects are ordinary files, so they also appear in the file browser. Everything below applies on top of your repository settings (encryption, piece size, ...).",
              row("s3_enabled", "Enable the S3 API", "Off by default. Requests are recognised by their AWS signature, so the web app and the S3 API share one address.", sw("s3_enabled")),
              row("s3_region", "Region name", "Clients must use the same name. Any value works; the default is fine.", text("s3_region", { placeholder: "us-east-1" })),
              row("s3_domain", "Virtual-host domain", "Optional. With s3.example.com pointing here (and a wildcard record), bucket.s3.example.com works too.", text("s3_domain", { placeholder: "s3.example.com" })),
              row("s3_cors", "Browser (CORS) origins", "Optional. * or a comma-separated list, to let web pages upload with presigned URLs.", text("s3_cors", { placeholder: "https://app.example.com" }))),
            d.enabled ? null : h("div", { class: "card", style: { borderColor: "var(--warn)" } }, "The S3 API is off. Turn it on above and press Save changes."),
            card("Access keys", "Keys give full access to the buckets they allow, so treat the secret like a password. A secret is shown once, when the key is created.",
              ...list,
              h("div", { style: { marginTop: "12px", fontWeight: 600 } }, "Create a key"),
              row(null, "Label", "", label), row(null, "Only these buckets", "Comma separated. Empty = all buckets.", scope),
              row(null, "Read-only", "Can list and download, never change anything.", h("label", { class: "switch" }, ro, h("span", { class: "track" }))),
              h("div", { style: { marginTop: "10px" } }, btn("Create access key", async () => {
                const r = await api("/api/s3/keys", { method: "POST", body: { label: label.value.trim(), readonly: ro.checked, buckets: scope.value.split(/[\s,]+/).filter(Boolean) } });
                fresh.replaceChildren(h("div", { class: "card", style: { borderColor: "var(--ok)" } }, h("b", null, "New key — copy the secret now, it will not be shown again"),
                  pre("Access key ID:     " + r.key.id + "\nSecret access key: " + r.key.secret),
                  btn("Copy both", () => copy("AWS_ACCESS_KEY_ID=" + r.key.id + "\nAWS_SECRET_ACCESS_KEY=" + r.key.secret))));
                label.value = scope.value = ""; ro.checked = false;
                const again = await api("/api/s3"); d.keys = again.keys;
              }, "primary")), fresh),
            card("Connect a client", "Path-style addressing, signature version 4.",
              h("dl", { class: "kv" }, h("dt", null, "Endpoint"), h("dd", { class: "mono" }, ep), h("dt", null, "Region"), h("dd", { class: "mono" }, rg), h("dt", null, "Buckets"), h("dd", null, d.buckets.length ? d.buckets.join(", ") : "none yet — create one with the client or add a top-level folder")),
              h("div", { class: "hint" }, "AWS CLI"),
              pre("aws configure set default.s3.addressing_style path\naws --endpoint-url " + ep + " --region " + rg + " s3 mb s3://my-bucket\naws --endpoint-url " + ep + " --region " + rg + " s3 cp file.zip s3://my-bucket/"),
              h("div", { class: "hint" }, "rclone"),
              pre("[ark]\ntype = s3\nprovider = Other\nendpoint = " + ep + "\nregion = " + rg + "\naccess_key_id = <key id>\nsecret_access_key = <secret>\nforce_path_style = true"),
              h("div", { class: "hint" }, "Python (boto3)"),
              pre("boto3.client(\"s3\", endpoint_url=\"" + ep + "\", region_name=\"" + rg + "\",\n    aws_access_key_id=\"<key id>\", aws_secret_access_key=\"<secret>\",\n    config=Config(s3={\"addressing_style\": \"path\"}))")));
        }
        draw();
        return box;
      },
      acct() {
        const cur = h("input", { class: "inp", type: "password", autocomplete: "current-password" });
        const nu = h("input", { class: "inp", autocomplete: "username", placeholder: "Leave empty to keep", autocapitalize: "none" });
        const np = h("input", { class: "inp", type: "password", autocomplete: "new-password" });
        const np2 = h("input", { class: "inp", type: "password", autocomplete: "new-password" });
        return card("Sign-in", "The default is ark / ark. Change it before exposing this server to the internet.",
          row(null, "Current password", "", cur), row(null, "New username", "", nu), row(null, "New password", "", np), row(null, "Repeat new password", "", np2),
          h("div", { style: { marginTop: "10px" } }, btn("Update account", async () => {
            if (np.value && np.value !== np2.value) throw new Error("The new passwords don't match");
            if (!np.value && !nu.value.trim()) throw new Error("Enter a new username or password");
            const r = await api("/api/account", { method: "POST", body: { current: cur.value, username: nu.value.trim(), password: np.value } });
            toast("Account updated"); cur.value = np.value = np2.value = nu.value = ""; if (hooks.account) hooks.account(r.user);
          }, "primary")));
      },
      maint() {
        const s = status.stats || {};
        return h("div", null,
          card("Storage", null, h("dl", { class: "kv" },
            h("dt", null, "Files"), h("dd", null, String(s.files ?? "—")), h("dt", null, "Folders"), h("dd", null, String(s.folders ?? "—")),
            h("dt", null, "Your data"), h("dd", null, s.bytes != null ? fmtBytes(s.bytes) : "—"), h("dt", null, "Repository size"), h("dd", null, status.repo_kb != null ? fmtBytes(status.repo_kb * 1024) + " (GitHub recommends staying under ~5 GB)" : "—"),
            h("dt", null, "Cache on disk"), h("dd", null, fmtBytes(status.cache_bytes || 0)), h("dt", null, "Branch"), h("dd", { class: "mono" }, status.branch))),
          card("Maintenance", "Safe to run any time.", h("div", { style: { display: "flex", gap: "8px", flexWrap: "wrap" } },
            btn("Refresh from GitHub", async () => { await api("/api/admin/refresh", { method: "POST", body: {} }); toast("Refreshed"); hooks.reload && hooks.reload(); }, "", "refresh"),
            btn("Clear cache", async () => { await api("/api/admin/clear-cache", { method: "POST", body: {} }); toast("Cache cleared"); }, ""),
            btn("Clean up unfinished uploads", async () => { const r = await api("/api/admin/cleanup", { method: "POST", body: {} }); toast(r.removed ? "Removed " + r.removed + " leftover piece" + (r.removed === 1 ? "" : "s") : "Nothing to clean up"); }, ""),
            btn("Compact history", async () => {
              if (await ask("Compact history?", "Replaces the branch history with one commit holding your current files, so deleted data stops counting against the repository's size. Your files are unaffected. History (old versions) is lost.", { ok: "Compact" })) { await api("/api/admin/squash", { method: "POST", body: {} }); toast("Started — follow it in Transfers"); hooks.jobs && hooks.jobs(); }
            }, "danger"))));
      },
      about() {
        return card("Ark Storage " + status.version, "Your own cloud storage on top of a GitHub repository. Open source, MIT licensed.",
          h("dl", { class: "kv" }, h("dt", null, "Repository"), h("dd", null, status.repo || status.repo_url || "not configured"), h("dt", null, "Visibility"), h("dd", null, status.private === undefined ? "—" : status.private ? "private" : "public"),
            h("dt", null, "git on server"), h("dd", null, status.git ? "available" : "MISSING — uploads need it")),
          h("p", { class: "hint" }, "Source and docs: ", h("a", { href: "https://github.com/Salehin-07/ark-storage", target: "_blank", rel: "noopener" }, "github.com/Salehin-07/ark-storage")));
      },
    };

    function render() {
      nav.replaceChildren(...TABS.map(([id, label]) => h("button", { type: "button", role: "tab", class: tab === id ? "on" : "", onclick: () => { tab = id; render(); } }, label)));
      body.replaceChildren(views[tab]());
    }

    async function save() {
      if (!Object.keys(drafts).length) return;
      const changes = {};
      for (const [k, v] of Object.entries(drafts)) changes[k] = v;
      try {
        const r = await api("/api/settings", { method: "PUT", body: { changes } });
        S = r.settings;
        for (const k of Object.keys(drafts)) delete drafts[k];
        saveBtn.disabled = true; dirtyNote.textContent = "";
        toast("Settings saved");
        status = await api("/api/status");
        render();
        if (hooks.saved) hooks.saved(S, changes);
      } catch (e) { toast(e.message, "bad"); throw e; }
    }

    const dlg = await modal({ title: "Settings", wide: true, nav, body, footExtra, buttons: [{ label: "Close", value: true }],
      ready: () => render() });
    return dlg;
  }

  // First-run guide: shown right after sign-in when no repository/token is configured yet.
  async function setup(hooks) {
    hooks = hooks || {};
    let S;
    try { S = (await api("/api/settings")).settings; } catch (e) { toast(e.message, "bad"); return; }
    let closeDlg = null, connected = null;
    const body = h("div");
    const msg = h("div", { class: "err", role: "alert", style: { marginTop: "8px" } });
    const inp = (o) => h("input", Object.assign({ class: "inp", spellcheck: false, autocapitalize: "none", autocomplete: "off" }, o));
    const field = (label, hint, ctl) => h("div", { class: "field", style: { marginBottom: "12px" } }, h("label", { class: "lbl" }, label), ctl, hint ? h("div", { class: "hint", style: { marginTop: "4px" } }, hint) : null);
    const repo = inp({ value: S.repo_url.value || "", placeholder: "https://github.com/you/your-storage" });
    const token = inp({ type: "password", autocomplete: "new-password", placeholder: S.token.set ? "•••••••• (already set — leave empty to keep)" : "github_pat_…" });
    const branch = inp({ value: S.branch.value || "ark-data", placeholder: "ark-data" });
    const go = h("button", { class: "btn primary", type: "button", onclick: () => run(go, step === 1 ? connect : finish) }, "Connect");
    let step = 1;
    const foot = h("div", { style: { display: "flex", flex: 1, justifyContent: "flex-end" } }, go);

    async function run(b, fn) {
      msg.textContent = ""; b.disabled = true; const old = b.textContent; b.textContent = "Working…";
      try { await fn(); } catch (e) { msg.textContent = e.message; } finally { b.disabled = false; b.textContent = old; if (step === 2) b.textContent = "Finish"; }
    }
    async function connect() {
      const changes = { repo_url: repo.value.trim(), branch: branch.value.trim() };
      if (!changes.repo_url) throw new Error("Enter your repository, for example you/your-storage.");
      if (token.value.trim()) changes.token = token.value.trim();
      else if (!S.token.set) throw new Error("Paste a GitHub access token.");
      await api("/api/settings", { method: "PUT", body: { changes } });
      const r = await api("/api/settings/test", { method: "POST", body: {} });
      if (r.can_push === false) throw new Error("Connected to " + r.repo + ", but this token can only read. Give it Contents: Read and write.");
      connected = r; S.token.set = true;
      if (hooks.defaultPw || r.private === false) { step = 2; drawStep(); return; }
      done();
    }
    const nu = inp({ placeholder: "Keep “ark”", autocomplete: "username" });
    const np = inp({ type: "password", autocomplete: "new-password" }), np2 = inp({ type: "password", autocomplete: "new-password" });
    const encSw = h("input", { type: "checkbox", role: "switch" }), phrase = inp({ type: "password", autocomplete: "new-password", placeholder: "Choose a long passphrase" });
    async function finish() {
      if (hooks.defaultPw && (np.value || nu.value.trim())) {
        if (np.value !== np2.value) throw new Error("The two passwords don't match.");
        const r = await api("/api/account", { method: "POST", body: { current: "ark", username: nu.value.trim(), password: np.value } });
        if (hooks.account) hooks.account(r.user);
      }
      if (encSw.checked) {
        if (!phrase.value) throw new Error("Enter a passphrase, or turn encryption off.");
        await api("/api/settings", { method: "PUT", body: { changes: { encrypt: true, passphrase: phrase.value } } });
      }
      done();
    }
    function done() { toast("Ark Storage is ready"); if (closeDlg) closeDlg(true); if (hooks.done) hooks.done(); }
    function drawStep() {
      go.textContent = step === 1 ? "Connect" : "Finish";
      if (step === 1) {
        body.replaceChildren(
          h("p", { style: { margin: "0 0 12px" } }, "Ark Storage keeps your files in a GitHub repository you own. Connect one to get started — it takes a minute."),
          field("Repository", "owner/repo or the full URL. A private, empty repository is best.", repo),
          field("Access token", "A fine-grained token with Contents: Read and write on that one repository.", token),
          h("details", { style: { marginBottom: "12px" } }, h("summary", { class: "muted", style: { cursor: "pointer" } }, "How do I get a token?"),
            h("ol", { class: "hint", style: { margin: "6px 0 0 18px", padding: 0 } },
              h("li", null, "Open ", h("a", { href: "https://github.com/settings/personal-access-tokens/new", target: "_blank", rel: "noopener" }, "GitHub → Settings → Fine-grained tokens → Generate"), "."),
              h("li", null, "Repository access: only select repositories → pick your storage repo."),
              h("li", null, "Permissions → Contents: Read and write. Generate, copy, paste above."))),
          h("details", { style: { marginBottom: "4px" } }, h("summary", { class: "muted", style: { cursor: "pointer" } }, "Advanced"), field("Storage branch", "Files live on their own branch, created automatically.", branch)),
          msg);
      } else {
        body.replaceChildren(
          h("p", { style: { margin: "0 0 12px" } }, `Connected to ${connected.repo}. Two quick things before you start:`),
          hooks.defaultPw ? h("div", { class: "card" }, h("h3", null, "Change the default sign-in"), h("div", { class: "hint" }, "You are still using ark / ark. Anyone who finds this server could sign in."),
            field("Username", "", nu), field("New password", "At least 4 characters.", np), field("Repeat password", "", np2)) : null,
          h("div", { class: "card", style: connected.private === false ? { borderColor: "var(--warn)" } : null }, h("h3", null, "Encrypt your files"),
            h("div", { class: "hint" }, connected.private === false ? "This repository is PUBLIC: without encryption anyone can read your files." : "Optional. Files are encrypted on this server before they reach GitHub."),
            h("label", { style: { display: "flex", gap: "8px", alignItems: "center", margin: "10px 0" } }, encSw, "Encrypt new files"),
            field("Passphrase", "Never shown again. If you lose it, encrypted files cannot be recovered.", phrase)),
          msg);
      }
    }
    drawStep();
    await modal({ title: "Welcome to Ark Storage", body, footExtra: foot, buttons: [{ label: "Skip for now", value: null }], dismiss: false, ready: (d, close) => { closeDlg = close; } });
  }

  window.Settings = { open, setup };
})();
