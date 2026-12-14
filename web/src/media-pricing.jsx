import React from 'react';
import {Alert,Button,Col,Form,Input,InputNumber,Row,Select} from 'antd';

const units={image:'按张数',second:'按时长',tokens:'按总 tokens',
  io_tokens:'按输入与输出 tokens',image_tokens:'按文本与图像 tokens'};

const priceFields={
  image:[['unit_rate','每张单价']],
  second:[['unit_rate','每秒单价']],
  tokens:[['unit_rate','每百万总 tokens 单价']],
  io_tokens:[['input_rate','每百万未命中输入 tokens 单价'],['cached_input_rate','每百万缓存命中输入 tokens 单价'],
    ['output_rate','每百万输出 tokens 单价']],
  image_tokens:[['input_rate','每百万文本输入 tokens 单价'],['image_input_rate','每百万图像输入 tokens 单价'],
    ['output_rate','每百万输出 tokens 单价']],
};

const resolutions=['480p','720p','1080p'];
export const emptyPriceRates={
  ...Object.fromEntries(Object.values(priceFields).flat().map(([key])=>[key,null])),
  resolution_rates:Object.fromEntries(resolutions.map(resolution=>[resolution,null])),
};

export function priceDraft(price,defaultMode){
  return {...emptyPriceRates,mode:defaultMode,currency:'CNY',...price,
    resolution_rates:{...emptyPriceRates.resolution_rates,...price?.resolution_rates}};
}

export function hasPriceRates(values,kind){
  return (priceFields[values.mode]||[]).some(([key])=>values[key]!=null)||
    kind==='video'&&values.mode==='second'&&resolutions.some(resolution=>values.resolution_rates?.[resolution]!=null);
}

export function serializePrice(values,kind){
  if(!values)return null;
  const price={currency:values.currency.trim().toUpperCase(),mode:values.mode,
    ...Object.fromEntries(priceFields[values.mode].map(([key])=>[key,values[key]]))};
  if(kind==='video'&&values.mode==='second'){
    const rates=resolutions.filter(resolution=>values.resolution_rates?.[resolution]!=null);
    if(rates.length)price.resolution_rates=Object.fromEntries(rates.map(resolution=>[resolution,values.resolution_rates[resolution]]));
  }
  return price;
}

export function callPriceFields(price,variant){
  const resolution=variant?.toLowerCase();
  const rate=price.resolution_rates?.[resolution];
  return rate!=null?[[resolution+' 每秒单价',rate]]:priceFields[price.mode].map(([key,label])=>[label,price[key]]);
}

export function MediaPriceFields({model,optional=false}){
  const form=Form.useFormInstance();
  const mode=Form.useWatch('mode',form);
  const hasRate=Form.useWatch(values=>hasPriceRates(values,model.kind),form);
  const needsRates=!optional||hasRate;
  const videoBySecond=model.kind==='video'&&mode==='second';
  const modes=model.kind==='image'?['image','tokens','io_tokens','image_tokens']:['second','tokens','io_tokens'];
  return <>
    <Form.Item name="mode" label="计费方式" extra={'此模型常用 '+units[model.default_mode]} rules={[{required:true}]}>
      <Select options={modes.map(value=>({value,label:units[value]}))}/>
    </Form.Item>
    <Form.Item name="currency" label="计价币种" rules={[{required:needsRates,pattern:/^[a-zA-Z]{3}$/,message:'请输入 3 位币种代码'}]}>
      <Input maxLength={3} placeholder="CNY"/>
    </Form.Item>
    {videoBySecond?<>
      <Row gutter={12}>
        {resolutions.map(resolution=><Col key={resolution} xs={24} sm={8}>
          <Form.Item name={['resolution_rates',resolution]} label={resolution+' 每秒单价'}>
            <InputNumber min={0} placeholder="选填" style={{width:'100%'}}/>
          </Form.Item>
        </Col>)}
      </Row>
      <Form.Item name="unit_rate" label="默认每秒单价"
        extra="未单独定价的分辨率使用默认单价。两处均留空时，该档位待定价。"
        dependencies={resolutions.map(resolution=>['resolution_rates',resolution])}
        rules={[{required:!optional&&!hasRate,message:'请填写至少一项每秒单价'}]}>
        <InputNumber min={0} placeholder="选填" style={{width:'100%'}}/>
      </Form.Item>
    </>:(priceFields[mode]||[]).map(([key,label])=><Form.Item key={key} name={key} label={label}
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
