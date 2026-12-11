const basePath = import.meta.env.BASE_URL.slice(0, -1);

export function appPath(path) {
  return !basePath || path.startsWith(basePath + '/') ? path : basePath + path;
}
