const region = new Intl.DisplayNames(['zh-CN'], {type:'region'});
const language = new Intl.DisplayNames(['zh-CN'], {type:'language'});

export function marketLabel({country,locale}){
  try { return region.of(country)+' / '+language.of(locale); }
  catch { return country+' / '+locale; }
}
