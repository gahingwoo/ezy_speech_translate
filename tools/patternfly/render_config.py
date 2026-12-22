#!/usr/bin/env python3
"""Generate app/templates/config.html: the settings page.

The admin panel used to edit config.yaml in a textarea, which hands the whole
document back from the browser — a key the page did not render was a key that
got dropped, and the save rewrote the file and took its comments with it. This
page sends named fields instead, through /api/config/fields, which refuses a
path that is not already in the file and refuses any path ending in a secret.
config/secrets.key and the file's format are untouched either way.

    python3 tools/patternfly/render_config.py

The fields, their labels and their help text are in config_schema.py; the help
comes from config.yaml's own comments.
"""
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from config_schema import GROUPS                      # noqa: E402
from render_admin import (ROOT, btn_icon, button,     # noqa: E402
                          icon, sprite)


def group_slug(title):
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def nav(groups):
    """PatternFly's navigation, down the page's own sidebar.

    A wizard was the other candidate and is the wrong shape: a wizard is for a
    task with a beginning and an end, done once. This is a reference surface
    you come back to, to change one setting out of fifty-nine, and a wizard
    would make that eleven steps. Navigation gives the same one-group-at-a-time
    reading with none of the marching."""
    items = []
    for i, (title, _desc, _fields) in enumerate(groups):
        slug = group_slug(title)
        items.append(
            '          <li class="pf-v6-c-nav__item">\n'
            '            <button class="pf-v6-c-nav__link%s" type="button"\n'
            '                    id="nav-%s" aria-current="%s"\n'
            '                    onclick="showConfigGroup(\'%s\')">\n'
            '              <span class="pf-v6-c-nav__link-text">%s</span>\n'
            '            </button>\n'
            '          </li>\n'
            % (" pf-m-current" if i == 0 else "", slug,
               "page" if i == 0 else "false", slug, title))
    items.append(
        '          <li class="pf-v6-c-nav__item">\n'
        '            <button class="pf-v6-c-nav__link" type="button" id="nav-advanced"\n'
        '                    aria-current="false" onclick="showConfigGroup(\'advanced\')">\n'
        '              <span class="pf-v6-c-nav__link-text">The file itself</span>\n'
        '            </button>\n'
        '          </li>\n')
    return ('      <nav class="pf-v6-c-nav" aria-label="Settings groups">\n'
            '        <ul class="pf-v6-c-nav__list">\n%s        </ul>\n'
            '      </nav>\n' % "".join(items))


def field_id(path):
    return "cfg-" + path.replace(".", "-")


def control(path, kind, options):
    """One PatternFly control, named by its dotted path so config.js can read
    the whole form back without a second table."""
    el_id, data = field_id(path), ' data-config-path="%s"' % path

    if kind == "switch":
        # PatternFly's switch states are all written input ~ toggle, so the
        # toggle has to be the input's sibling. Wrapped in the label, as this
        # was, none of them could match and the switch never showed itself on.
        return ('''          <div class="pf-v6-c-switch">
            <input class="pf-v6-c-switch__input" type="checkbox" id="%s"%s>
            <span class="pf-v6-c-switch__toggle"></span>
            <label class="pf-v6-c-switch__label" for="%s"></label>
          </div>''' % (el_id, data, el_id))

    if kind == "select":
        opts = "".join('<option value="%s">%s</option>' % o for o in options)
        return ('''          <span class="pf-v6-c-form-control">
            <select id="%s"%s>%s</select>
            <span class="pf-v6-c-form-control__utilities">
              <span class="pf-v6-c-form-control__toggle-icon">%s</span>
            </span>
          </span>''' % (el_id, data, opts, icon("angle-down")))

    return ('''          <span class="pf-v6-c-form-control">
            <input type="%s" id="%s"%s>
          </span>''' % ("number" if kind == "number" else "text", el_id, data))


def group_card(title, description, fields, first=False):
    body = []
    for path, label, kind, help_text, options in fields:
        el_id = field_id(path)
        helper = ""
        if help_text:
            helper = ('        <div class="pf-v6-c-form__helper-text">%s</div>\n'
                      % help_text)
        body.append('''      <div class="pf-v6-c-form__group">
        <div class="pf-v6-c-form__group-label">
          <label class="pf-v6-c-form__label" for="%s">
            <span class="pf-v6-c-form__label-text">%s</span>
          </label>
        </div>
        <div class="pf-v6-c-form__group-control">
%s
        </div>
%s      </div>
''' % (el_id, label, control(path, kind, options), helper))

    desc = ""
    if description:
        desc = ('      <div class="pf-v6-c-card__body config-card__intro">%s</div>\n'
                % description)

    return '''    <section class="pf-v6-c-card config-card" data-config-group="%s"%s>
      <div class="pf-v6-c-card__header">
        <div class="pf-v6-c-card__header-main">
          <h2 class="pf-v6-c-card__title-text">%s</h2>
        </div>
      </div>
%s      <div class="pf-v6-c-card__body">
        <div class="pf-v6-c-form">
%s        </div>
      </div>
    </section>
''' % (group_slug(title), "" if first else " hidden", title, desc, "".join(body))


def advanced_card():
    """The old editor, kept as the way to reach a setting this page does not
    model. It still rewrites the whole file, so it says so."""
    return '''    <section class="pf-v6-c-card config-card" id="rawEditorCard"
             data-config-group="advanced" hidden>
      <div class="pf-v6-c-card__header">
        <div class="pf-v6-c-card__header-main">
          <h2 class="pf-v6-c-card__title-text">Edit config.yaml directly</h2>
        </div>
      </div>
      <div id="rawEditorBody">
        <div class="pf-v6-c-card__body">
          <div class="pf-v6-c-alert pf-m-warning pf-m-inline">
            <div class="pf-v6-c-alert__icon">%s</div>
            <p class="pf-v6-c-alert__title">Saving here rewrites the whole file and
              drops its comments. The fields above change one setting at a time and
              leave the rest of the file alone.</p>
          </div>
          <p class="pf-v6-c-form__helper-text">Passwords and secrets read as
            <code>***</code> and are put back untouched on save.</p>
          <span class="pf-v6-c-form-control pf-m-textarea config-editor">
            <textarea id="configEditorTextarea" spellcheck="false"
                      aria-label="config.yaml" placeholder="Loading…"></textarea>
          </span>
        </div>
        <div class="pf-v6-c-card__footer">
%s
        </div>
      </div>
    </section>
''' % (icon("exclamation-triangle"),
       button("Save the file", "saveRawConfig()", "save", "secondary", indent=10))


def build():
    cards = "".join(group_card(title, description, fields, first=(i == 0))
                    for i, (title, description, fields) in enumerate(GROUPS))

    return '''<!DOCTYPE html>
<!-- Generated by tools/patternfly/render_config.py. Edit that, not this. -->
<html lang="en" data-version="{{ app_version }}" data-edition="{{ edition }}">

<head>
  <meta charset="UTF-8">
  <meta content="width=device-width, initial-scale=1.0" name="viewport">
  <!-- The saved theme, before the first frame. The page scripts apply it at
       DOMContentLoaded, which is a frame too late: a reader who chose dark saw
       the page arrive light and turn over. Same two lines theme.js paints
       with, inline so nothing has to be fetched first. -->
  <script>
    try {
      var t = localStorage.getItem('theme');
      if (t) {
        document.documentElement.setAttribute('data-theme', t);
        document.documentElement.classList.toggle('pf-v6-theme-dark', t === 'dark');
      }
    } catch (e) {}
  </script>
  <title>EzySpeech - Settings</title>
  <!-- Favicon will be set by OEM loader -->
  <link href="{{ static_url('patternfly/patternfly-config.css') }}" rel="stylesheet">
  <link href="{{ static_url('css/admin.css') }}" rel="stylesheet">
  <script src="{{ static_url('js/oem-loader.js') }}"></script>
</head>

<body data-theme="light" data-page="admin">
  <a class="pf-v6-c-skip-to-content pf-v6-c-button pf-m-primary" href="#main-content">Skip to content</a>

%(sprite)s
  <ul class="pf-v6-c-alert-group pf-m-toast toast-container" id="toastContainer" role="list"
      aria-live="polite" aria-atomic="true"></ul>

  <div class="pf-v6-c-page">
    <header class="pf-v6-c-masthead pf-m-display-inline-on-md" role="banner">
      <div class="pf-v6-c-masthead__main">
        <!-- Below xl the groups are a drawer, and without this there was no
             way to open it: the panel slid off the left and nothing in the
             masthead brought it back, so on a narrow window the list of
             settings groups was simply gone. -->
        <span class="pf-v6-c-masthead__toggle">
          <button class="pf-v6-c-button pf-m-hamburger pf-m-plain" type="button" id="mobileMenuToggle"
                  aria-controls="configSidebar" aria-expanded="true"
                  aria-label="Toggle the settings groups"
                  onclick="toggleMobileMenu()"><span class="pf-v6-c-button__icon"><svg viewBox="0 0 10 10" class="pf-v6-c-button--hamburger-icon pf-v6-svg" width="1em" height="1em" aria-hidden="true"><path class="pf-v6-c-button--hamburger-icon--top" d="M1,1 L9,1"/><path class="pf-v6-c-button--hamburger-icon--middle" d="M1,5 L9,5"/><path class="pf-v6-c-button--hamburger-icon--arrow" d="M1,5 L1,5 L1,5"/><path class="pf-v6-c-button--hamburger-icon--bottom" d="M9,9 L1,9"/></svg></span></button>
        </span>
        <div class="pf-v6-c-masthead__brand">
          <!-- The name of the thing is the way back to it, which is what a
               masthead brand is everywhere else. .brand and the order of its
               two spans are what oem-loader.js writes a customer's icon and
               name into. -->
          <a class="pf-v6-c-masthead__logo brand" href="/admin">
            {%% if edition != 'demo' %%}<span aria-hidden="true"><img class="pf-v6-c-brand brand-mark"
                 src="{{ static_url('img/mabc-mark.png') }}" width="208" height="208" alt=""></span>{%% endif %%}
            <span>EzySpeech Admin</span>
          </a>
        </div>
      </div>

      <div class="pf-v6-c-masthead__content">
%(back)s
        <!-- The theme, one tap from anywhere rather than two dialogs deep. The
             moon and the sun are both in it; the stylesheet shows the one for
             the theme it switches to, and updateThemeUI() keeps the label. -->
        <button class="pf-v6-c-button pf-m-plain masthead-action theme-toggle" type="button"
                id="themeToggle" aria-label="Dark Mode" title="Dark Mode"
                onclick="toggleTheme()">%(moon)s%(sun)s</button>
%(logout)s
      </div>
    </header>

    <!-- Backdrop behind the groups when they are a drawer, below xl. -->
    <div class="pf-v6-c-backdrop sidebar-overlay" id="sidebarOverlay" aria-hidden="true" hidden
         onclick="toggleMobileMenu()"></div>

    <!-- The groups, down the page's own sidebar: one is shown at a time, so
         changing one setting is never a scroll through fifty-eight others. -->
    <div class="pf-v6-c-page__sidebar" id="configSidebar" aria-label="Settings groups">
      <div class="pf-v6-c-page__sidebar-body">
%(nav)s      </div>
    </div>

    <div class="pf-v6-c-page__main-container">
      <main class="pf-v6-c-page__main" id="main-content" tabindex="-1">
        <section class="pf-v6-c-page__main-section">
          <div class="config-page">
            <div class="content-header">
              <h1 class="pf-v6-c-title pf-m-2xl">Settings</h1>
            </div>
            <p class="pf-v6-c-form__helper-text config-page__intro">
              These are the settings in <code id="configPath">config/config.yaml</code>.
              Ports, secrets and the servers themselves only take effect after a
              restart. The admin password and the signing keys are held in
              <code>config/secrets.key</code> and are not editable here.
            </p>

%(cards)s%(advanced)s
          </div>
        </section>
      </main>
    </div>
  </div>

  <!-- The save bar, shown by config.js once something has changed. -->
  <div class="config-actions" id="configActions" hidden role="region" aria-label="Unsaved changes">
    <span class="config-actions__count" id="configDirtyCount" role="status" aria-live="polite"></span>
%(discard)s
%(save)s
  </div>

  <!-- The gate. config.js asks for the password again before it loads anything. -->
  <div class="pf-v6-c-backdrop app-modal" id="configPasswordModal"
       onclick="if(event.target===this)cancelConfigGate()">
    <div class="pf-v6-c-modal-box pf-m-sm" role="dialog" aria-modal="true"
         aria-labelledby="configPasswordModalTitle">
      <header class="pf-v6-c-modal-box__header">
        <h1 class="pf-v6-c-modal-box__title pf-m-icon" id="configPasswordModalTitle">
          <span class="pf-v6-c-modal-box__title-icon">%(lock)s</span>
          <span class="pf-v6-c-modal-box__title-text">Confirm identity</span>
        </h1>
      </header>
      <div class="pf-v6-c-modal-box__body">
        <p class="pf-v6-c-modal-box__description">Enter your admin password to open
          the settings.</p>
        <div class="pf-v6-c-input-group">
          <div class="pf-v6-c-input-group__item pf-m-fill">
            <span class="pf-v6-c-form-control">
              <input type="password" id="configPasswordInput" placeholder="Admin password"
                     aria-label="Admin password"
                     onkeydown="if(event.key==='Enter')confirmConfigGate()">
            </span>
          </div>
          <div class="pf-v6-c-input-group__item">
            <button class="pf-v6-c-button pf-m-control" type="button"
                    aria-controls="configPasswordInput" aria-pressed="false"
                    aria-label="Show password" data-i18n-title="showPassword"
                    onclick="togglePasswordField(this)">
              <span class="pf-v6-c-button__icon">%(eye)s%(eyeslash)s</span>
            </button>
          </div>
        </div>
      </div>
      <footer class="pf-v6-c-modal-box__footer">
%(cancel)s
%(confirm)s
      </footer>
    </div>
  </div>

  <script src="{{ static_url('js/i18n/core.js') }}"></script>
  <script src="{{ static_url('js/theme.js') }}"></script>
  <script src="{{ static_url('js/sidebar.js') }}"></script>
  <script src="{{ static_url('js/config.js') }}"></script>
</body>

</html>
''' % {
        "sprite": sprite(),
        "cards": cards,
        "nav": nav(GROUPS),
        "advanced": advanced_card(),
        "lock": icon("lock"),
        "eye": icon("eye", "pf-v6-svg icon-eye"),
        "eyeslash": icon("eye-slash", "pf-v6-svg icon-eye-slash"),
        "moon": icon("moon", "pf-v6-svg icon-moon"),
        "sun": icon("sun", "pf-v6-svg icon-sun"),
        "back": button("Dashboard", "window.location.href='/admin'", "angle-left",
                       "link pf-m-inline", extra=' aria-label="Back to the dashboard"',
                       indent=8),
        "logout": button("Logout", "logout()", "sign-out-alt", "plain masthead-action",
                         extra=' aria-label="Logout"', indent=8),
        "discard": button("Discard", "discardChanges()", None, "link", indent=4),
        "save": button("Save changes", "saveChanges()", "save", "primary",
                       el_id="configSaveButton", indent=4),
        "cancel": button("Cancel", "cancelConfigGate()", None, "link", indent=8),
        "confirm": button("Confirm", "confirmConfigGate()", None, "primary", indent=8),
    }


if __name__ == "__main__":
    out = ROOT / "app/templates/config.html"
    out.write_text(build(), encoding="utf-8")
    print("wrote %s (%d bytes)" % (out.relative_to(ROOT), out.stat().st_size))
