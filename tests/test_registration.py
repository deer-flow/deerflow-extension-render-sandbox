from deerflow_extension_render_sandbox import install


def test_starter_installs_without_contributions():
    assert install(object(), {}) is None
