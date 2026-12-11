import React from 'react';
import {Alert,Button,Form,Input,InputNumber,Select} from 'antd';

const units={image:'按张数',second:'按时长',tokens:'按总 tokens',
  io_tokens:'按输入与输出 tokens',image_tokens:'按文本与图像 tokens'};

export const priceFields={
  image:[['unit_rate','每张单价']],
  second:[['unit_rate','每秒单价']],
  tokens:[['unit_rate','每百万总 tokens 单价']],
  io_tokens:[['input_rate','每百万未命中输入 tokens 单价'],['cached_input_rate','每百万缓存命中输入 tokens 单价'],
    ['output_rate','每百万输出 tokens 单价']],
  image_tokens:[['input_rate','每百万文本输入 tokens 单价'],['image_input_rate','每百万图像输入 tokens 单价'],
    ['output_rate','每百万输出 tokens 单价']],
};

export function serializePrice(values){
  return values?{currency:values.currency.trim().toUpperCase(),mode:values.mode,
    ...Object.fromEntries(priceFields[values.mode].map(([key])=>[key,values[key]]))}:null;
}

export function MediaPriceFields({model,optional=false}){
  const form=Form.useFormInstance();
  const mode=Form.useWatch('mode',form);
  const hasRate=Form.useWatch(values=>(priceFields[values.mode]||[]).some(([key])=>values[key]!=null),form);
  const needsRates=!optional||hasRate;
  const modes=model.kind==='image'?['image','tokens','io_tokens','image_tokens']:['second','tokens','io_tokens'];
  return <>
    <Form.Item name="mode" label="计费方式" extra={'此模型常用 '+units[model.default_mode]} rules={[{required:true}]}>
      <Select options={modes.map(value=>({value,label:units[value]}))}/>
    </Form.Item>
    <Form.Item name="currency" label="计价币种" rules={[{required:needsRates,pattern:/^[a-zA-Z]{3}$/,message:'请输入 3 位币种代码'}]}>
      <Input maxLength={3} placeholder="CNY"/>
    </Form.Item>
    {(priceFields[mode]||[]).map(([key,label])=><Form.Item key={key} name={key} label={label}
      rules={[{required:needsRates&&key!=='cached_input_rate',message:'请输入单价'}]}>
      <InputNumber min={0} placeholder={optional||key==='cached_input_rate'?'选填':undefined} style={{width:'100%'}}/>
    </Form.Item>)}
  </>;
}

export function MediaPriceDraft({model,optional,canClear,clearPending,onClear,saveLabel='保存单价'}){
  if(clearPending)return <Alert type="info" showIcon title={'单价待清空，点击「'+saveLabel+'」后生效。'}
    action={<Button size="small" onClick={()=>onClear(false)}>撤销清空</Button>}/>;
  return <>
    <MediaPriceFields model={model} optional={optional}/>
    {canClear&&<Button type="link" onClick={()=>onClear(true)}>清空单价</Button>}
  </>;
}
