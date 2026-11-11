// Groups an answer's references by file name, in order of first appearance.
// Returns [{ name, detail }] where detail is the muted second line. Without sections it reads "p. 5, 11"; with
// sections each page keeps its own: "p. 7, 4.2 Access review" (the mockup) or "p. 7, 4.2 Access review; p. 9, 5.3".
// A section without a page (Word documents) is listed on its own. Pages are sorted and deduplicated.
const byNumber = (a, b) => String(a).localeCompare(String(b), undefined, { numeric: true })

function sectionLabel(ref) {
  return [ref.section_number, ref.section_title]
    .map((part) => (part == null ? '' : String(part).trim()))
    .filter(Boolean)
    .join(' ')
}

export function groupReferences(references) {
  const files = new Map()
  for (const ref of references || []) {
    if (!ref?.name) continue
    const file = files.get(ref.name) || { name: ref.name, pages: new Map(), loose: new Set() }
    const section = sectionLabel(ref)
    if (ref.page_number != null) {
      const sections = file.pages.get(ref.page_number) || new Set()
      if (section) sections.add(section)
      file.pages.set(ref.page_number, sections)
    } else if (section) {
      file.loose.add(section)
    }
    files.set(ref.name, file)
  }
  return [...files.values()].map(({ name, pages, loose }) => {
    const sorted = [...pages.keys()].sort(byNumber)
    const anySection = sorted.some((page) => pages.get(page).size)
    const paged = anySection
      ? sorted.map((page) => [`p. ${page}`, ...pages.get(page)].join(', ')).join('; ')
      : sorted.length ? `p. ${sorted.join(', ')}` : ''
    return { name, detail: [paged, ...loose].filter(Boolean).join('; ') }
  })
}
