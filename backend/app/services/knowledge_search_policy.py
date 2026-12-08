"""Per-turn KB recovery: one semantic rewrite, no native-timeout amplification."""

import unicodedata


def query_key(args):
    query = ' '.join(unicodedata.normalize('NFKC', str(args.get('query', ''))).casefold().split())
    return query, args.get('document_type')


class KnowledgeSearchPolicy:
    def __init__(self):
        self.first_empty = None
        self.rewrite = None
        self.status = 'not_requested'
        self.paused = False
        self.prefetch_key = None
        self.prefetch_sufficient = False
        self.supplement_used = False

    def finish_prefetch(self, query, document_type=None):
        self.prefetch_key = query_key({'query': query, 'document_type': document_type})

    @property
    def stopped(self):
        return self.paused or self.prefetch_sufficient or self.supplement_used or self.rewrite is not None

    def check(self, args, cached=None):
        if self.paused:
            return 'local_search_paused'
        if self.prefetch_sufficient:
            return 'knowledge_prefetch_sufficient'
        key = query_key(args)
        if self.prefetch_key is not None:
            if self.supplement_used:
                return 'knowledge_search_exhausted'
            if key == self.prefetch_key:
                return 'knowledge_query_rewrite_required'
            return None
        if cached is not None and not cached.get('error'):
            return None  # Reuse still runs the handler's current permission check.
        if self.first_empty is not None:
            if self.rewrite is not None:
                return 'knowledge_search_exhausted'
            if key[0] == self.first_empty[0]:
                return 'knowledge_query_rewrite_required'
        return None

    def observe(self, args, result):
        code = (result.get('error') or {}).get('code')
        key = query_key(args)
        if self.prefetch_key is not None:
            self.supplement_used = True
        elif self.first_empty is not None and key != self.first_empty and not result.get('reused'):
            self.rewrite = key  # An attempted rewrite consumes its allowance even if it fails.
        if code == 'local_search_timeout':
            self.status, self.paused = 'unavailable', True
        elif not code and not result.get('reused'):
            if result.get('references') or result.get('wiki_pages'):
                self.status = 'found'
            else:
                self.status = 'no_relevant_results'
                if self.first_empty is None:
                    self.first_empty = key

    def snapshot(self):
        can_rewrite = (self.first_empty is not None or self.prefetch_key is not None) and not self.stopped
        exhausted = self.rewrite is not None or self.supplement_used
        return {'status': self.status, 'can_rewrite': can_rewrite, 'rewrite_used': exhausted,
                'paused': self.paused,
                'notice': ('本轮资料库检索超时，相关信息未能通过这次检索核实。'
                           if self.paused else ''),
                'instruction': (
                    '本轮停止调用知识库工具，不再更换关键词重试；回答须明确说明资料库检索超时、相关信息未核实。'
                    '仅依据已取得的证据或通用知识给出有条件的建议，不得断言资料库没有相关内容。'
                    if self.paused else
                    '使用已有正文作答，资料不足处如实说明。' if self.prefetch_sufficient else
                    '已有资料优先使用；缺少关键信息时可改写关键词或指定资料类型补查一次。'
                    if can_rewrite else
                    '已完成一次改写补查，不再发起新的知识库查询；已有正文直接支持结论才引用，否则给出通用建议并说明证据不足。'
                    if exhausted else
                    '优先使用已有相关正文，只有证据不足时才补充查找。')}
