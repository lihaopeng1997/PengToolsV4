# -*- coding: utf-8 -*-
"""统一聊天组件。思考内容只活在控件内存里。"""

from ui.chat_kit.approval_card import InlineApprovalCard
from ui.chat_kit.bubble import ErrorCard, MessageBubble, PhaseLine, ThinkingBlock, ToolStepLine
from ui.chat_kit.composer import (
    ChatComposerInput,
    Composer,
    ImeEnterGuard,
    install_composer_drop_target,
    install_ime_enter_guard,
)
from ui.chat_kit.context_meter import ContextUsageSnapshot, ContextWindowPillButton, ContextWindowPopup
from ui.chat_kit.controller import ChatController
from ui.chat_kit.markdown import CodeBlock, MarkdownBody
from ui.chat_kit.view import ChatView, format_chat_clock

__all__ = [
    'ChatComposerInput',
    'ChatController',
    'ChatView',
    'CodeBlock',
    'Composer',
    'ContextUsageSnapshot',
    'ContextWindowPillButton',
    'ContextWindowPopup',
    'ErrorCard',
    'ImeEnterGuard',
    'InlineApprovalCard',
    'MarkdownBody',
    'MessageBubble',
    'PhaseLine',
    'ThinkingBlock',
    'ToolStepLine',
    'format_chat_clock',
    'install_composer_drop_target',
    'install_ime_enter_guard',
]
