"""触发器输出条件表达式解析器与内部回执适配器对象。

从 `xgent_app/sections/shell_triggers.py` 拆出，零共享命名空间依赖。
"""

from __future__ import annotations

import re
from typing import Any, List, Optional, Tuple


class TriggerConditionExpression:
    """智能解析条件表达式：默认字面量匹配，支持正则和逻辑运算。

    语法示例：
        READY                    → 字面量匹配 "READY"
        READY AND SUCCESS        → 逻辑组合
        "error.*timeout"         → 正则匹配
        /error.*/i               → 正则 + 忽略大小写
        (READY OR STARTED) AND SUCCESS  → 括号分组
    """

    def __init__(self, expression: str):
        self.expression = (expression or '').strip()
        if not self.expression:
            raise ValueError('condition.when 不能为空')
        self.tokens = self._tokenize(self.expression)
        self.index = 0
        self.ast = self._parse_or()
        if self.index != len(self.tokens):
            raise ValueError(f"condition.when 存在多余内容: {self.tokens[self.index][1]}")
        self.literals = list(dict.fromkeys(self._collect_literals(self.ast)))
        self.matched: set = set()
        self.carry = ''
        self.max_literal_length = max(len(item) for item in self.literals)

    @staticmethod
    def _tokenize(expression: str) -> List[Tuple[str, Any]]:
        """智能分词：裸词视为字面量，引号和斜杠包裹的特殊处理。"""
        tokens: List[Tuple[str, Any]] = []
        index = 0
        while index < len(expression):
            char = expression[index]
            if char.isspace():
                index += 1
                continue
            if char in '()':
                tokens.append((char, char))
                index += 1
                continue

            # 正则表达式：/pattern/flags
            if char == '/':
                index += 1
                pattern_chars: List[str] = []
                while index < len(expression):
                    if expression[index] == '\\' and index + 1 < len(expression):
                        pattern_chars.append(expression[index])
                        pattern_chars.append(expression[index + 1])
                        index += 2
                        continue
                    if expression[index] == '/':
                        break
                    pattern_chars.append(expression[index])
                    index += 1
                if index >= len(expression):
                    raise ValueError('condition.when 中的正则表达式没有闭合（缺少结束 /）')
                index += 1  # 跳过结束 /
                # 收集 flags（i, m, s 等）
                flags = []
                while index < len(expression) and expression[index].isalpha():
                    flags.append(expression[index])
                    index += 1
                pattern = ''.join(pattern_chars)
                if not pattern:
                    raise ValueError('condition.when 正则表达式不能为空')
                # 正则表达式作为特殊 LITERAL 存储，运行时匹配
                tokens.append(('REGEX', (pattern, ''.join(flags))))
                continue

            # 引号字符串
            if char in {'"', "'"}:
                quote = char
                index += 1
                value: List[str] = []
                while index < len(expression):
                    char = expression[index]
                    if char == '\\' and index + 1 < len(expression):
                        value.append(expression[index + 1])
                        index += 2
                        continue
                    if char == quote:
                        break
                    value.append(char)
                    index += 1
                if index >= len(expression) or expression[index] != quote:
                    raise ValueError(f'condition.when 中的字符串没有闭合（缺少结束 {quote}）')
                literal = ''.join(value)
                if not literal:
                    raise ValueError('condition.when 不允许空字符串')
                tokens.append(('LITERAL', literal))
                index += 1
                continue

            # 裸词：AND/OR 关键字或字面量
            end = index
            while end < len(expression) and not expression[end].isspace() and expression[end] not in '()/':
                end += 1
            word = expression[index:end]
            upper_word = word.upper()
            if upper_word in {'AND', 'OR'}:
                tokens.append((upper_word, upper_word))
            else:
                # 裸词自动视为字面量
                tokens.append(('LITERAL', word))
            index = end
        if not tokens:
            raise ValueError('condition.when 不能为空')
        return tokens

    def _accept(self, token_type: str) -> Optional[Tuple[str, Any]]:
        if self.index < len(self.tokens) and self.tokens[self.index][0] == token_type:
            token = self.tokens[self.index]
            self.index += 1
            return token
        return None

    def _parse_or(self):
        node = self._parse_and()
        while self._accept('OR'):
            node = ('OR', node, self._parse_and())
        return node

    def _parse_and(self):
        node = self._parse_primary()
        while self._accept('AND'):
            node = ('AND', node, self._parse_primary())
        return node

    def _parse_primary(self):
        literal = self._accept('LITERAL')
        if literal:
            return ('LITERAL', literal[1])
        regex = self._accept('REGEX')
        if regex:
            return ('REGEX', regex[1])
        if self._accept('('):
            node = self._parse_or()
            if not self._accept(')'):
                raise ValueError('condition.when 缺少右括号')
            return node
        found = self.tokens[self.index][1] if self.index < len(self.tokens) else '表达式末尾'
        raise ValueError(f'condition.when 语法错误，意外内容: {found}')

    @classmethod
    def _collect_literals(cls, node) -> List[str]:
        """收集所有字面量和正则表达式（用于确定最大长度）。"""
        if node[0] == 'LITERAL':
            return [node[1]]
        if node[0] == 'REGEX':
            # 正则表达式：返回模式字符串用于估算carry长度
            pattern, _ = node[1]
            # 使用合理的最大匹配长度估算（正则可能匹配任意长度）
            return [pattern[:100] if len(pattern) < 100 else 'X' * 100]
        return cls._collect_literals(node[1]) + cls._collect_literals(node[2])

    def feed(self, output: str) -> bool:
        """增量喂入输出，检查条件是否满足。"""
        combined = self.carry + (output or '')
        for literal in self.literals:
            if literal not in self.matched and literal in combined:
                self.matched.add(literal)

        # 检查正则表达式匹配
        self._check_regex_matches(combined)

        carry_length = max(0, self.max_literal_length - 1)
        self.carry = combined[-carry_length:] if carry_length else ''
        return self.is_satisfied()

    def _check_regex_matches(self, text: str):
        """检查AST中的正则表达式是否匹配。"""
        def check_node(node):
            if node[0] == 'REGEX':
                pattern, flags = node[1]
                regex_key = f"REGEX:{pattern}:{flags}"
                if regex_key not in self.matched:
                    regex_flags = 0
                    if 'i' in flags:
                        regex_flags |= re.IGNORECASE
                    if 'm' in flags:
                        regex_flags |= re.MULTILINE
                    if 's' in flags:
                        regex_flags |= re.DOTALL
                    try:
                        if re.search(pattern, text, regex_flags):
                            self.matched.add(regex_key)
                    except re.error:
                        pass  # 忽略正则表达式错误
            elif node[0] in ('AND', 'OR'):
                check_node(node[1])
                check_node(node[2])

        check_node(self.ast)

    def is_satisfied(self) -> bool:
        """检查条件是否完全满足。"""
        def evaluate(node) -> bool:
            if node[0] == 'LITERAL':
                return node[1] in self.matched
            if node[0] == 'REGEX':
                pattern, flags = node[1]
                regex_key = f"REGEX:{pattern}:{flags}"
                return regex_key in self.matched
            if node[0] == 'AND':
                return evaluate(node[1]) and evaluate(node[2])
            return evaluate(node[1]) or evaluate(node[2])
        return evaluate(self.ast)

    def matched_literals(self) -> List[str]:
        """返回已匹配的字面量（不包括正则的内部键）。"""
        result = []
        for item in self.literals:
            if item in self.matched:
                result.append(item)
        # 添加正则匹配的描述
        for key in self.matched:
            if key.startswith('REGEX:'):
                parts = key.split(':', 2)
                if len(parts) >= 2:
                    result.append(f"/{parts[1]}/{parts[2] if len(parts) > 2 else ''}")
        return result


class _SelfTriggerMessage:
    def __init__(self, bot: Any, chat_id: int):
        self.bot = bot
        self.chat_id = chat_id

    async def reply_text(self, text: str, **kwargs):
        return await self.bot.send_message(chat_id=self.chat_id, text=text, **kwargs)


class _SelfTriggerUpdate:
    def __init__(self, bot: Any, chat_id: int):
        self.effective_chat = type('SelfTriggerChat', (), {'id': chat_id})()
        self.message = _SelfTriggerMessage(bot, chat_id)
        self.callback_query = None


class _SelfTriggerContext:
    def __init__(self, bot: Any):
        self.bot = bot
