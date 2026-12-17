"""Every version of the rule file that has been on main, oldest first.

A rule file's hash says whether two releases have the same rules, not
which came first. This list adds the order: a release knows its own rules
and every earlier version, so a database carrying a hash that is not here
was written by a later release. `seed --reset` asks exactly that before
it drops anything.

A change to the rules appends its new `MODEL_HASH` here, and never removes
a line; `tests/commit/test_committed_artefacts.py` fails until it does.
"""

RULE_VERSIONS: tuple[str, ...] = (
    "sha256:7045468e03712a8bdaf66e6f2d43337bbf9b88c0803c6bbb34f597735fcc3897",  # 11/06/2026
    "sha256:299c7ad07ee34fac2de81eaf9a39fa381e820fcd25ac8097c8a04054507dab9d",  # 25/09/2026
    "sha256:5438bd9d897a93a3ec82a124ac39bce60964c0e03c8c56ac61dddc9844b5e08b",  # 30/09/2026
    "sha256:972e70fdf62d107dbc8a5b4ab3944b269f3c1fe1222528f530a4c37aa5dba83d",  # 12/10/2026
    "sha256:09f8072bb999da0ba14c7176fa7067e24f48856e772549312f6dbd00935feef0",  # 12/10/2026
    "sha256:cece3f7264c38cb7af98fc046f8dea8b40d51ccecec96785381b6b63756fd5c5",  # 21/10/2026
    "sha256:6abb3f1631c44d87c78d78b024a9c90f3de0a99fbaa68bf90066354f3310d52a",  # 10/11/2026
    "sha256:61c2662bfa7cf652cb4fdbfa6493ea8dc513ce237d7775b3f5a04c7bcc95ae59",  # 10/11/2026
    "sha256:89917eeaaaabd3b8a83625e75649e269bd578db28e38592da6382486737d9e5a",  # 11/11/2026
    "sha256:1d543745024d022cadbce861178da6dfd2dc9e25f1a8af74b29facb8cec81c81",  # 11/11/2026
    "sha256:caf21a0e7df4a87f7fbd572dfb18712abb8fe8b7cbda2a926f49678b4da63935",  # 16/11/2026
    "sha256:e039683926aa982565b28ab56c42703a9f044ad35cf4493189377892c52a169f",  # 16/11/2026
    "sha256:ff14484939d3054a74e5087263af7f483d76b06958ff520b61cff5fbb610acec",  # 18/11/2026
    "sha256:ba7374d421b11e15d97668b51018db0c7ec89ff9c5aa8107dd475ea05c4eb759",  # 18/11/2026
    "sha256:b643f2e4716c94b8a41527f19563d08050ab74e1ae03df5f23743ea52a47c61a",  # 06/12/2026
    "sha256:61aa82eece2dd96af348b285a69dd5f658bda99e9ff3f8223412fee93caa95da",  # 06/12/2026
    "sha256:f29f60287ceb01d0d57e5adcc352ef3c46c8352d4b260beabbc5637a6339dc5d",  # 13/12/2026
    "sha256:39f9f26e7c6337ff7390655c68049ec628e0aa48bc510d0a305e8d12afefe3d3",  # 14/12/2026
    "sha256:e06d68f20d79baa4d7e1dbf85cdc348436b61512829106f94b4014f72bbdbe20",  # 16/12/2026
    "sha256:965b5872e148d946a2445170723d4446492e08e199fc435b3291a95da18dd77d",  # 17/12/2026
)
