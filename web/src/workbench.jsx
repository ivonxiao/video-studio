import React, { useEffect, useRef, useState } from 'react';
import {
  Alert, Breadcrumb, Button, Drawer, Empty, Form, Grid, Input, Layout, Menu, Modal, Progress, Select, Skeleton, Table, Upload,
} from 'antd';
import {AppstoreOutlined,ArrowRightOutlined,CloudUploadOutlined,ControlOutlined,FileImageOutlined,FolderOpenOutlined,MenuOutlined,PlaySquareOutlined,PlusOutlined,SearchOutlined,VideoCameraFilled} from '@ant-design/icons';
import {LimitInput} from './attempts.jsx';
import Production from './production.jsx';
import ModelSettings from './model-settings.jsx';
import './workbench.css';

const countries = 'AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW';
const languages = 'ar ar-EG ar-SA bg bn ca cs da de de-AT el en en-AU en-CA en-GB en-IN en-US es es-419 es-AR es-ES es-MX et fa fi fil fr fr-CA gu he hi hr hu id is it ja kk km kn ko lo lt lv ml mr ms my ne nl no pa pl pt-PT pt-BR ro ru sk sl sr sv sw ta te th tr uk ur vi yue zh-CN zh-Hans zh-Hant zh-HK zh-TW';
const regionName = new Intl.DisplayNames(['zh-CN'], { type: 'region' });
const languageName = new Intl.DisplayNames(['zh-CN'], { type: 'language' });
function languageLabel(code) {
  try { return languageName.of(code); }
  catch { return code; }
}
const countryOptions = countries.split(' ').map((code) => ({
  value: code, label: regionName.of(code) + ' · ' + code,
})).sort((a, b) => a.label.localeCompare(b.label, 'zh-CN'));
const languageOptions = languages.split(' ').map((code) => ({
  value: code, label: languageLabel(code) + ' · ' + code,
})).sort((a, b) => a.label.localeCompare(b.label, 'zh-CN'));
const VIDEO_EXTENSIONS = '.mp4,.mov,.m4v,.webm,.mkv';
const MAX_VIDEO_BYTES = 1024 ** 3;

function targetLabel(project) {
  return project.country && project.locale
    ? regionName.of(project.country) + ' / ' + languageLabel(project.locale)
    : '待设置目标市场';
}

function sizeLabel(bytes) {
  const mib = bytes / (1024 ** 2);
  return mib < 1 ? Math.max(1, Math.round(bytes / 1024)) + ' KB' : mib.toFixed(1) + ' MB';
}

function timeLabel(seconds) {
  const rounded = Math.round(seconds);
  return Math.floor(rounded / 60) + ':' + String(rounded % 60).padStart(2, '0');
}

function mediaPath(projectId, videoId) {
  return '/api/projects/' + projectId + '/videos/' + videoId;
}

function sendVideo(projectId, item, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const query = new URLSearchParams({ filename: item.file.name });
    xhr.open('PUT', mediaPath(projectId, item.id) + '?' + query);
    xhr.upload.onprogress = ({ loaded, total, lengthComputable }) => {
      if (lengthComputable) onProgress(Math.min(99, Math.round(loaded * 100 / total)));
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(xhr.response);
      } else {
        reject(new Error(xhr.response?.detail || '上传失败，请重试'));
      }
    };
    xhr.onerror = () => reject(new Error('连接中断，请重试'));
    xhr.onabort = xhr.onerror;
    xhr.responseType = 'json';
    xhr.send(item.file);
  });
}

function ProjectList({ projects, onCreate }) {
  const [query,setQuery]=useState('');
  const filtered=projects.filter(p=>[p.title,targetLabel(p)].some(v=>v.toLowerCase().includes(query.trim().toLowerCase())));
  return (
    <>
      <div className="studio-heading">
        <div><h1>短剧项目</h1><p>共 {projects.length} 部短剧</p></div>
        <Button type="primary" icon={<PlusOutlined/>} onClick={onCreate}>新建短剧</Button>
      </div>
      {projects.length ? (
        <section className="studio-card library-card">
          <Input prefix={<SearchOutlined/>} allowClear aria-label="搜索短剧" placeholder="搜索剧名或目标市场" value={query} onChange={e=>setQuery(e.target.value)}/>
          <Table rowKey="id" dataSource={filtered} scroll={{x:480}} pagination={{pageSize:12,hideOnSinglePage:true}}
            locale={{emptyText:'没有匹配的短剧'}} columns={[
              {title:'剧名',dataIndex:'title',render:(name,p)=><a className="library-title" href={'#/projects/'+p.id}>{name}</a>},
              {title:'分集',dataIndex:'video_count',render:n=>n+' 集'},
              {title:'目标版本',render:(_,p)=>targetLabel(p)},
              {title:'',width:65,render:(_,p)=><Button type="text" href={'#/projects/'+p.id} icon={<ArrowRightOutlined/>} aria-label={'打开'+p.title}/>}
            ]}/>
        </section>
      ) : (
        <div className="studio-empty">
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有短剧项目" />
        </div>
      )}
    </>
  );
}

function TargetEditor({ project, request, setProject, setDirty, beginRef, uploading }) {
  const [form] = Form.useForm();
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState(null);
  const startOnSave = useRef(false);
  const [limit,setLimit]=useState(3);
  function directionFor(country, language) {
    return project.market_directions?.[country + '/' + language] || {characters: '', settings: '', props: ''};
  }
  const locale = Form.useWatch('locale', form) ?? project.locale;
  const options=[...languageOptions];
  if (locale && !options.some((item) => item.value === locale)) {
    options.push({ value: locale, label: languageLabel(locale) + ' · ' + locale });
  }

  async function save(values) {
    setSaving(true);
    setNotice(null);
    try {
      const saved = await request('/api/projects/' + project.id + '/target', 'PUT', values);
      setProject((current) => ({ ...current, country: saved.country, locale: saved.locale, market_directions: saved.market_directions }));
      setDirty(false);
      setNotice({ type: 'success', title: '目标版本已保存' });
      if (startOnSave.current) await beginRef.current?.(limit);
    } catch (failure) {
      setNotice({ type: 'error', title: failure.message });
    } finally {
      startOnSave.current = false;
      setSaving(false);
    }
  }

  return (
    <section className="studio-section studio-target" aria-labelledby="target-title">
      <h2 id="target-title">目标版本</h2>
      <p className="studio-section-note">按目标市场重新选角、设计场景和替换道具。目标语言用于画面文字和对白配音。</p>
      <Form form={form} layout="vertical" requiredMark={false} onFinish={save}
        onValuesChange={(changes, values) => {
          setNotice(null); setDirty(true);
          if ('country' in changes || 'locale' in changes) {
            form.setFieldValue('art_direction', directionFor(values.country, values.locale));
          }
        }}
        initialValues={{ country: project.country ?? undefined, locale: project.locale ?? undefined,
          art_direction: directionFor(project.country, project.locale) }}>
        <Form.Item name="country" label="目标国家或地区" rules={[{ required: true, message: '请选择目标国家或地区' }]}>
          <Select options={countryOptions} showSearch={{ optionFilterProp: 'label' }} placeholder="搜索或选择国家" />
        </Form.Item>
        <Form.Item name="locale" label="目标语言" rules={[{ required: true, message: '请选择目标语言' }]}>
          <Select options={options} showSearch={{ optionFilterProp: 'label' }}
            placeholder="搜索或选择配音语言" />
        </Form.Item>
        <details className="art-direction">
          <summary>全剧转绘设定</summary>
          <p className="studio-section-note">可填写原剧元素及其目标形象。留空时按目标市场转绘，已填写的设定随本语言版本应用到各集。</p>
          {[['characters','角色','人物的目标长相、发型与服装'], ['settings','场景','反复出现的地点、建筑与陈设'],
            ['props','道具','关键物件的造型、标识与剧情线索']].map(([key, title, hint]) =>
            <Form.Item key={key} name={['art_direction', key]} label={title}>
              <Input.TextArea placeholder={hint} maxLength={140} showCount autoSize={{minRows:2,maxRows:5}} />
            </Form.Item>)}
        </details>
        <div><LimitInput value={limit} onChange={setLimit}/><p className="form-hint">用于新委托。已有版本可在制作总览调整。</p></div>
        <div className="target-actions">
          <Button type={project.videos.length ? 'default' : 'primary'} htmlType="submit" loading={saving}
            onClick={() => {startOnSave.current = false;}}>保存目标版本</Button>
          {project.videos.length > 0 && <Button type="primary" htmlType="submit" loading={saving} disabled={uploading}
            onClick={() => {startOnSave.current = true;}}>保存并交给 Agent</Button>}
        </div>
        {project.videos.length>0 && <p className="form-hint">委托后自动解析全剧。已连接视觉模型时会按识别模式发送分集视频或证据帧并按接口计费，未连接时会保存任务。</p>}
      </Form>
      {notice && <Alert className="studio-notice" showIcon {...notice} />}
    </section>
  );
}

function VideoLibrary({ project, setProject, uploading, setUploading }) {
  const [uploads, setUploads] = useState([]);
  const [preview, setPreview] = useState(null);
  const [playError, setPlayError] = useState(false);
  const busy = useRef(false);

  function update(id, fields) {
    setUploads((current) => current.map((item) => item.id === id ? { ...item, ...fields } : item));
  }

  async function transfer(items) {
    busy.current = true;
    setUploading(true);
    try {
      for (const item of items) {
        update(item.id, { state: 'uploading', progress: 0, error: null });
        try {
          const video = await sendVideo(project.id, item, (progress) => update(item.id, { progress }));
          setProject((current) => {
            if (current?.id !== project.id) return current;
            const videos = [...current.videos.filter(({ id }) => id !== video.id), video];
            return { ...current, videos: videos.sort((left, right) => left.position - right.position) };
          });
          setUploads((current) => current.filter(({ id }) => id !== item.id));
        } catch (failure) {
          update(item.id, { state: 'failed', error: failure.message });
        }
      }
    } finally {
      busy.current = false;
      setUploading(false);
    }
  }

  function selectFiles(file, selection) {
    if (file.uid === selection[0]?.uid && !busy.current) {
      const items = [...selection].sort((a, b) => a.name.localeCompare(b.name, 'zh-CN', { numeric: true }))
        .map((selected) => {
          const extension = selected.name.slice(selected.name.lastIndexOf('.')).toLowerCase();
          const supported = VIDEO_EXTENSIONS.split(',').includes(extension);
          const error = !supported ? '此格式暂不支持' : selected.size > MAX_VIDEO_BYTES ? '超过 1 GB' : null;
          return {
            id: crypto.randomUUID(), file: selected, state: error ? 'invalid' : 'waiting', progress: 0, error,
          };
        });
      setUploads((current) => [...current, ...items]);
      const ready = items.filter(({ state }) => state === 'waiting');
      if (ready.length) void transfer(ready);
    }
    return Upload.LIST_IGNORE;
  }

  return (
    <section className="studio-section studio-media" aria-labelledby="media-title">
      <div className="studio-section-title">
        <h2 id="media-title">分集视频</h2>
        <span>{project.videos.length} 集</span>
      </div>
      <Upload.Dragger multiple accept={VIDEO_EXTENSIONS} beforeUpload={selectFiles} showUploadList={false}
        disabled={uploading}>
        <CloudUploadOutlined className="upload-symbol"/>
        <p className="studio-upload-title">{uploading ? '正在上传分集视频' : '点击选择或拖入视频'}</p>
        <p className="studio-upload-note">可一次选择多集，每个视频最大 1 GB</p>
      </Upload.Dragger>
      {uploads.length > 0 && (
        <ul className="studio-uploads">
          {uploads.map((item) => (
            <li key={item.id}>
              <div><strong>{item.file.name}</strong>{item.error && <p role="alert">{item.error}</p>}</div>
              {item.state === 'uploading' && <Progress percent={item.progress} size="small" />}
              {item.state === 'waiting' && <span>等待上传</span>}
              {item.state === 'failed' && <Button size="small" disabled={uploading} onClick={() => transfer([item])}>重试</Button>}
              {item.state === 'invalid' && <Button size="small" type="text"
                onClick={() => setUploads((current) => current.filter(({ id }) => id !== item.id))}>移除</Button>}
            </li>
          ))}
        </ul>
      )}
      {project.videos.length > 0 && (
        <ol className="studio-videos">
          {project.videos.map((video) => (
            <li key={video.id}>
              <span className="studio-episode">第 {video.position} 集</span>
              <div className="studio-video-file"><strong>{video.filename}</strong>
                <span>{timeLabel(video.duration)} · {sizeLabel(video.size)}</span></div>
              <Button size="small" onClick={() => { setPlayError(false); setPreview(video); }}>预览</Button>
            </li>
          ))}
        </ol>
      )}
      <Drawer
        title={preview ? '第 ' + preview.position + ' 集 · ' + preview.filename : '视频预览'}
        open={!!preview} onClose={() => setPreview(null)} size="large"
      >
        {preview && (
          <>
            <video className="studio-player" controls preload="metadata"
              src={mediaPath(project.id, preview.id) + '/file'} onError={() => setPlayError(true)} />
            {playError && <Alert type="warning" showIcon title="当前浏览器无法播放这个编码" />}
          </>
        )}
      </Drawer>
    </section>
  );
}

export default function Workbench({ request }) {
  const beginRef = useRef(null);
  const [dirty, setDirty] = useState(false);
  const [route, setRoute] = useState(window.location.hash);
  const [projects, setProjects] = useState([]);
  const [project, setProject] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [newId, setNewId] = useState(null);
  const [creating, setCreating] = useState(false);
  const [formError, setFormError] = useState(null);
  const [uploading, setUploading] = useState(false);
  const [form] = Form.useForm();
  const parsed=route.match(/^#\/projects\/([a-f0-9-]{36})(?:\/(overview|setup|assets|(delivery)(?:\/([a-f0-9-]{36})\/([a-f0-9-]{36}))?))?\/?$/);
  const projectId=parsed?.[1];
  const view=parsed?.[3] || parsed?.[2] || (project?.country && project?.videos.length?'overview':'setup');
  const episodeRoute=parsed?.[5]?{run:parsed[4],episode:parsed[5]}:null;
  const [mobileNav,setMobileNav]=useState(false);
  const [modelPanel,setModelPanel]=useState(null);
  function openModel(resume){
    setMobileNav(false);
    setModelPanel({resume});
  }
  const {md:desktop}=Grid.useBreakpoint();
  function navigate(key){
    if(key==='projects' && uploading)return;
    window.location.hash=key==='projects'?'/':'/projects/'+projectId+'/'+key;
    setMobileNav(false);
  }

  useEffect(() => {
    const onRouteChange = () => setRoute(window.location.hash);
    window.addEventListener('hashchange', onRouteChange);
    return () => window.removeEventListener('hashchange', onRouteChange);
  }, []);

  useEffect(() => {
    let current = true;
    setLoading(true);
    setError(null);
    setDirty(false);
    const path = projectId ? '/api/projects/' + projectId : '/api/projects';
    request(path).then((data) => {
      if (current) (projectId ? setProject : setProjects)(data);
    }).catch((failure) => {
      if (current) setError(failure.message);
    }).finally(() => {
      if (current) setLoading(false);
    });
    return () => { current = false; };
  }, [projectId, request]);

  function startProject() {
    form.resetFields();
    setFormError(null);
    setNewId(crypto.randomUUID());
  }

  async function create({ title }) {
    setCreating(true);
    setFormError(null);
    try {
      const saved = await request('/api/projects', 'POST', { id: newId, title });
      setNewId(null);
      window.location.hash = '/projects/' + saved.id + '/setup';
    } catch (failure) {
      setFormError(failure.message);
    } finally {
      setCreating(false);
    }
  }

  const sections=[
    {key:'overview',icon:<AppstoreOutlined/>,label:'制作总览'},
    {key:'setup',icon:<CloudUploadOutlined/>,label:'素材与目标'},
    {key:'assets',icon:<FileImageOutlined/>,label:'资产与造型'},
    {key:'delivery',icon:<PlaySquareOutlined/>,label:'分集交付'},
  ];
  const sectionName=sections.find(s=>s.key===view)?.label;
  const rail=<><div className="brand-block"><span className="brand-mark"><VideoCameraFilled/></span>
    <div><strong>Video Studio</strong><small>短剧转绘工作台</small></div></div>
    <nav aria-label="工作台导航"><Menu mode="inline" selectedKeys={[projectId?view:'projects']} onClick={({key})=>navigate(key)}
      items={[{key:'projects',icon:<FolderOpenOutlined/>,label:'短剧项目',disabled:uploading},...(projectId?[{type:'group',label:'当前项目',children:sections}]:[])]}/></nav>
    <Button type="text" className="rail-settings" onClick={()=>openModel()} icon={<ControlOutlined/>}>模型配置</Button></>;
  return (
    <Layout className="studio-shell console-shell">
      {desktop && <Layout.Sider width={212} theme="light" className="console-rail">{rail}</Layout.Sider>}
      <Drawer placement="left" size={240} title="工作台导航" open={!desktop&&mobileNav} onClose={()=>setMobileNav(false)} styles={{body:{padding:0}}}>{rail}</Drawer>
      <Layout className="console-body"><Layout.Header className="console-top">
        {!desktop&&<Button type="text" icon={<MenuOutlined/>} aria-label="打开导航" onClick={()=>setMobileNav(true)}/>}
        <Breadcrumb items={[{title:<a href="#/" onClick={e=>uploading&&e.preventDefault()}>短剧项目</a>},...(projectId&&project?[{title:project.title},{title:sectionName}]:[])]}/>
      </Layout.Header><Layout.Content className="studio-main">
        {error && <Alert type="error" showIcon title={error} />}
        {loading && <Skeleton active />}
        {!loading && !error && !projectId && <ProjectList projects={projects} onCreate={startProject} />}
        {!loading && !error && project && project.id === projectId && (
          <>
            <div className="studio-heading studio-detail-heading">
              <div><h1>{episodeRoute?'分集工作台':view==='overview'?project.title:sectionName}</h1><p>{view==='overview'?'整剧制作总览':project.title} · {targetLabel(project)} · {project.videos.length} 集</p></div>
              {view==='overview' && <Button icon={<CloudUploadOutlined/>} onClick={()=>navigate('setup')}>管理素材</Button>}
            </div>
            <div hidden={view==='setup'}><Production key={'production-' + project.id} project={project} request={request}
              uploading={uploading} dirty={dirty} beginRef={beginRef} view={view} episodeRoute={episodeRoute} navigate={navigate} openModel={openModel} /></div>
            <div className="studio-grid" hidden={view!=='setup'} key={project.id}>
              <VideoLibrary project={project} setProject={setProject} uploading={uploading} setUploading={setUploading} />
              <TargetEditor project={project} request={request} setProject={setProject} setDirty={setDirty} beginRef={beginRef} uploading={uploading} />
            </div>
          </>
        )}
      </Layout.Content></Layout>
      <Drawer title="模型配置" open={!!modelPanel} onClose={()=>setModelPanel(null)} size={500} destroyOnHidden>
        {modelPanel&&<ModelSettings request={request} embedded afterSave={modelPanel.resume?async()=>{
          if(await modelPanel.resume())setModelPanel(null);
          else throw new Error('配置已保存，可在任务中继续解析。');
        }:undefined}/>}
      </Drawer>
      <Modal title="新建短剧" open={!!newId} okText="创建短剧" cancelText="取消" confirmLoading={creating}
        onOk={() => form.submit()} onCancel={() => { if (!creating) setNewId(null); }}>
        <Form form={form} layout="vertical" requiredMark={false} onFinish={create} disabled={creating}>
          <Form.Item name="title" label="短剧名称"
            rules={[{ required: true, whitespace: true, message: '请输入短剧名称' }]}>
            <Input placeholder="输入短剧名称" maxLength={100} />
          </Form.Item>
        </Form>
        {formError && <Alert type="error" showIcon title={formError} />}
      </Modal>
    </Layout>
  );
}
