"""The Settings page's sections, in order: the Settings header links to each, and the command palette offers each to admins,
found by its title or the words after it, which name the settings it holds."""

SETTINGS_SECTIONS = [
    ("/admin/projects", "Projects", "fa-solid fa-folder-tree", "repository repo git dbt directory branch"),
    (
        "/admin/connections",
        "Connections",
        "fa-solid fa-plug",
        "motherduck token username service account organization database",
    ),
    (
        "/admin/users",
        "People",
        "fa-solid fa-users",
        "users accounts invite invites roles admin operator viewer email address",
    ),
    (
        "/admin/service-accounts",
        "Service Accounts",
        "fa-solid fa-robot",
        "api tokens apps automation bots ci integrations bi metrics rate limit",
    ),
    (
        "/admin/sign-in",
        "Sign-in",
        "fa-solid fa-right-to-bracket",
        "single sign-on sso oidc entra okta passkeys certificate identity provider",
    ),
    ("/admin/github", "GitHub", "fa-brands fa-github", "app webhook secret deliveries pull requests ci"),
    ("/admin/email", "Email", "fa-solid fa-envelope", "resend api key sender address alerts deliveries"),
    (
        "/admin/branding",
        "Branding",
        "fa-solid fa-palette",
        "app name icon favicon opengraph og image link preview accent color theme",
    ),
    (
        "/admin/updates",
        "Updates",
        "fa-solid fa-arrows-rotate",
        "update upgrade version release install dbt automatic channel stable main notifications alerts recipients",
    ),
    ("/admin/audit", "Audit Log", "fa-solid fa-clock-rotate-left", "history changes who"),
]
