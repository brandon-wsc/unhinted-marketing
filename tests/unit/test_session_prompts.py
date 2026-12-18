"""Lock prompt snippets for research policy and reviewer voice scope."""

from internal.session.prompts import (
    BRAINSTORM,
    CHAT,
    EDIT_COPY,
    EXECUTOR_POST,
    QUERY_GENERATOR,
    REVIEWER,
    SESSION_AGENT,
    THREAD_RECAP,
    TREND_SEARCH,
)


def test_query_generator_splits_entity_from_product() -> None:
    assert '["usagi", "Usagi favorite food", "rabbit feed"]' in QUERY_GENERATOR
    assert "One conjunct per query" in QUERY_GENERATOR
    assert 'NOT ["Usagi rabbit food"]' in QUERY_GENERATOR


def test_query_generator_follow_up_rewrites_from_prior_question() -> None:
    assert "prior「usagi想食嘅兔糧」+ now「Chiikawa」" in QUERY_GENERATOR
    assert 'NOT ["Chiikawa Hong Kong"]' in QUERY_GENERATOR
    assert "recent_thread" in QUERY_GENERATOR


def test_chat_does_not_fuse_across_search_queries() -> None:
    assert "metrics.query" in CHAT
    assert "Do not merge hits" in CHAT
    assert "signals_trusted" in CHAT


def test_downstream_prompts_respect_signals_trusted() -> None:
    assert "signals_trusted" in TREND_SEARCH
    assert "signals_trusted" in BRAINSTORM
    assert "signals_trusted" in EXECUTOR_POST
    assert "signals_trusted" in REVIEWER


def test_brainstorm_honors_locked_image_format() -> None:
    """UAT S3: tone feedback must not rewrite a sticky comic into 單圖."""
    assert "image_format" in BRAINSTORM
    assert "comic_4panel" in BRAINSTORM
    assert "angle_feedback" in BRAINSTORM
    assert "4 格漫畫" in BRAINSTORM


def test_executor_post_image_format_beats_brief_vehicle() -> None:
    assert "image_format" in EXECUTOR_POST
    assert "authoritative" in EXECUTOR_POST


def test_writer_prompts_keep_banned_term_guidance() -> None:
    for prompt in (EXECUTOR_POST, EDIT_COPY):
        assert "流量" in prompt
        assert "衝流量" in prompt
        assert "種草" in prompt
        assert "like" in prompt


def test_session_agent_prompt_documents_native_history_layout() -> None:
    assert "final message is the JSON state block" in SESSION_AGENT
    assert "latest is the user's current text" in SESSION_AGENT
    assert "thread_summary" in SESSION_AGENT
    assert "saved to the transcript" in SESSION_AGENT
    assert "do not repeat what you already said" in SESSION_AGENT


def test_thread_recap_prompt_is_structured_working_memory() -> None:
    assert "working memory" in THREAD_RECAP
    assert "6–12 short bullet lines" in THREAD_RECAP
    assert "newer messages override older ones" in THREAD_RECAP
    assert "Never invent" in THREAD_RECAP
    assert "Return the text only" in THREAD_RECAP
    assert "no JSON" in THREAD_RECAP


def test_reviewer_prompt_drops_lexical_list_and_keeps_semantic_craft() -> None:
    assert "衝流量" not in REVIEWER
    assert "種草" not in REVIEWER
    assert "漲粉" not in REVIEWER
    assert "賦能" not in REVIEWER
    assert "今日想同大家分享" not in REVIEWER
    assert "voice_warnings" in REVIEWER
    assert "mainland marketingese" in REVIEWER
    assert "流量" in REVIEWER
    assert "scene hook" in REVIEWER
    assert "roast_level" in REVIEWER
    assert "signals_trusted" in REVIEWER
