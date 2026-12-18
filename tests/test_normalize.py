from firstsignal.normalize import canonical_key, canonical_url, jaccard, title_tokens


def test_canonical_url_strips_noise():
    u = "HTTP://WWW.Example.COM/Path/?utm_source=x&ref=hn&fbclid=1&a=2#frag"
    assert canonical_url(u) == "https://example.com/Path?a=2"


def test_canonical_url_trailing_slash_and_root():
    assert canonical_url("https://example.com/") == "https://example.com"
    assert canonical_url("https://example.com/a/b/") == "https://example.com/a/b"


def test_github_key():
    assert canonical_key("https://github.com/Owner/Repo/tree/main?utm_x=1") == "gh:owner/repo"
    assert canonical_key("https://www.github.com/owner/repo.git") == "gh:owner/repo"


def test_huggingface_key():
    assert canonical_key("https://huggingface.co/Org/Model-7B") == "hf:org/model-7b"
    assert canonical_key("https://huggingface.co/spaces/org/demo") == "hf:spaces/org/demo"


def test_hn_resolves_linked_url():
    hn = "https://news.ycombinator.com/item?id=123"
    assert canonical_key(hn, "https://github.com/a/b") == "gh:a/b"
    assert canonical_key(hn) == "hn:123"


def test_generic_key():
    assert canonical_key("https://www.foo.com/blog/post/?utm_medium=x") == "foo.com/blog/post"


def test_title_tokens_and_jaccard():
    t = title_tokens("Show HN: The Fastest Vector DB for GPUs")
    assert t == {"fastest", "vector", "db", "gpus"}
    assert jaccard({"a", "b"}, {"a", "b"}) == 1.0
    assert jaccard(set(), {"a"}) == 0.0
