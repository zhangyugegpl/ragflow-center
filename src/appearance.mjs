const storageKey = 'ragflow-appearance'

export function readAppearance(storage) {
  try { return (storage || globalThis.localStorage)?.getItem(storageKey) === 'dark' ? 'dark' : 'light' }
  catch { return 'light' }
}

export function applyAppearance(value, root = document.documentElement) {
  const appearance = value === 'dark' ? 'dark' : 'light'
  root.classList.toggle('dark', appearance === 'dark')
  root.style.colorScheme = appearance
  return appearance
}

export function setAppearance(value, storage, root = document.documentElement) {
  const appearance = applyAppearance(value, root)
  try { (storage || globalThis.localStorage)?.setItem(storageKey, appearance) } catch { /* 受限浏览器仍可在当前页面切换外观。 */ }
  return appearance
}
