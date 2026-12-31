"""User-facing diagnostics for a single model request, safe to persist with a run."""
import re
from json import JSONDecodeError

from httpx import ReadTimeout
from openai import APIConnectionError, APIResponseValidationError, APIStatusError, APITimeoutError
from pydantic import ValidationError

from .render_services import ServiceFailure


class ModelFailure(ServiceFailure):
    def __init__(self, title, detail, hint, *, model, protocol, stage, images, **extra):
        self.diagnostic = dict(title=title, detail=detail, hint=hint, model=model, protocol=protocol,
                               stage=stage, images=images, **extra)
        super().__init__(f"{stage}失败 · {title}。{detail}")

    def for_test(self):
        info = self.diagnostic
        parts = [str(self), info['model'], info['protocol'], info['hint']]
        if info.get('request_id'):
            parts.append('请求 ID '+info['request_id'])
        return ' · '.join(parts)


def safe_text(value, secret):
    if not isinstance(value, str):
        return ''
    if secret:
        value=value.replace(secret,'[已隐藏]')
    # Inspect neither echoed request payloads nor complete SDK response bodies.
    value=re.split(r'(?i)(?:request body|request payload|messages|input_image|image_url|input_text)["\s]*[:=]',value,maxsplit=1)[0]
    value=re.sub(r'(?i)data:[^\s"\']*','[图片已隐藏]',value)
    value=re.sub(r'(?i)https?://[^\s"\']+', '[地址已隐藏]', value)
    value=re.sub(r'(?i)(?:bearer\s+|(?:api[-_ ]?key|token|password|secret|credential|authorization)["\s]*[:=]["\s]*)(?:bearer\s+)?[^\s,;}"\']+', '[密钥已隐藏]', value)
    value=re.sub(r'(?i)\b(?:sk-|ak-)[a-z0-9_-]+|[A-Za-z0-9+/=_-]{80,}', '[已隐藏]', value)
    return ' '.join(value.split())[:400]


def schema_details(exc,secret,*,limit=3):
    descriptions={"invalid_evidence_box":"证据框须为 0–1 范围内的 [x,y,宽,高]",
                  "missing_character_look":"角色缺少造型编号或名称",
                  "missing_asset_timestamp":"缺少视频范围内的出场秒数",
                  "duplicate_video_asset":"资产或造型编号重复",
                  "invalid_pending_candidate":"须引用待定位列表中的唯一编号",
                  "invalid_pending_target":"请选择同类资产，登记角色身份时须提供造型名称",
                  "invalid_pending_span":"出场区间须在视频范围内且结束晚于开始",
                  "json_invalid":"JSON 不完整或无法解析","missing":"缺少必填字段",
                  "literal_error":"字段值不在允许范围内","extra_forbidden":"删除未在 schema 中声明的字段",
                  "missing_visible_characters":"已有出场证据，请补充画面中可见的角色和造型"}
    issues=[]
    for error in exc.errors(include_input=False,include_url=False,include_context=True)[:limit]:
        path=".".join(str(value) for value in error["loc"]) or "输出"
        kind=error["type"]
        context=error.get("ctx") or {}
        description=descriptions.get(kind,safe_text(kind,secret))
        if kind in {"beat_character_count_mismatch","shot_asset_reference","shot_description_language"}:
            description=safe_text(error["msg"],secret)
        if kind in {"script_action_timing", "script_dialogue_timing", "script_dialogue_changed",
                    "script_shot_count", "script_unbound_actor", "script_h3_english"}:
            description=safe_text(error["msg"],secret)
            if kind=="script_h3_english":
                description=f"H3 的 {context['field']} 需要使用英文"
            if isinstance(context.get("shot_number"),int):
                path=f"镜头 {context['shot_number']}"
            elif isinstance(context.get("window"),int):
                path=f"段内第 {context['window']} 镜"
        length=context.get("max_length")
        if kind=="string_too_long" and isinstance(length,int):
            description=f"string_too_long，最多 {length} 字符，请压缩描述"
        issues.append(f"{safe_text(path,secret)}（{description}）")
    return "、".join(issues) or "模型输出未通过结构校验。"


def diagnostic(exc, config, stage, images):
    secret=config.api_key.get_secret_value()
    def text(value):
        return safe_text(value,secret)
    def fail(title,detail,hint,**extra):
        return ModelFailure(title,detail,hint,model=text(config.model),protocol=config.protocol,
                            stage=stage,images=images,**extra)
    if isinstance(exc,APIStatusError):
        payload=exc.body if isinstance(exc.body,dict) else {}
        body=payload.get('error',payload)
        if not isinstance(body,dict):
            body={'message':body}
        status=exc.status_code
        hint={
            400:'请根据接口提示核对模型支持的输入和请求参数。',
            401:'请检查此接口保存的 API 密钥。',
            403:'请核对账户的模型访问权限。',
            404:'请核对接口地址、模型或接入点 ID，以及所选协议。',
            413:'本次请求超过接口大小限制，请核对接口的图像输入限制。',
            429:'请检查账户额度与限流状态，再从断点继续。',
        }.get(status,'请根据供应商状态和错误说明处理后重试。')
        request_id=getattr(exc,'request_id',None) or next((exc.response.headers[h] for h in
            ('x-request-id','x-tt-logid','request-id') if h in exc.response.headers),None)
        code=text(body.get('code')) or text(body.get('type'))
        return fail(f'模型接口返回 HTTP {status}',text(body.get('message')) or code or '接口未提供错误说明。',
                    hint,http_status=status,code=code,request_id=text(request_id))
    if isinstance(exc,APITimeoutError):
        extra=dict(category='read_timeout') if isinstance(exc.__cause__,ReadTimeout) else {}
        return fail('模型请求超时','等待接口响应超过本次请求的超时限制。','请检查服务响应速度，然后从断点继续。',**extra)
    if isinstance(exc,APIConnectionError):
        return fail('模型连接失败','客户端未收到 HTTP 响应。','请检查接口地址、网络和代理设置。')
    if isinstance(exc,ValidationError):
        return fail('模型文本中的字段不符合要求',schema_details(exc,secret),
                    '请核对提示中的字段内容，或从已保存的进度重试。',category="schema_validation")
    if isinstance(exc,(JSONDecodeError,APIResponseValidationError)):
        return fail('模型接口响应格式错误','响应不是所选协议要求的 JSON 结构。','请检查接口地址和协议是否匹配。')
    return fail('模型接口调用失败',type(exc).__name__,'请核对接口协议及模型服务状态。')
