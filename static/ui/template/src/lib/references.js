// Groups an answer's references by file name, in order of first appearance.
// Returns [{ name, detail }] where detail is the muted second line: "p. 5, 11", plus ", <section>" for each
// distinct section, number and title (the mockup reads "p. 7, 4.2 Access review" or "p. 5, 3.1"). Pages are sorted and deduplicated.
export function groupReferences(references) {
  const files = new Map()
  for (const ref of references || []) {
    if (!ref?.name) continue
    const file = files.get(ref.name) || { name: ref.name, pages: new Set(), sections: new Set() }
    if (ref.page_number != null) file.pages.add(ref.page_number)
    const section = [ref.section_number, ref.section_title]
      .map((part) => (part == null ? '' : String(part).trim()))
      .filter(Boolean)
      .join(' ')
    if (section) file.sections.add(section)
    files.set(ref.name, file)
  }
  return [...files.values()].map(({ name, pages, sections }) => {
    const sorted = [...pages].sort((a, b) => String(a).localeCompare(String(b), undefined, { numeric: true }))
    const parts = [...(sorted.length ? [`p. ${sorted.join(', ')}`] : []), ...sections]
    return { name, detail: parts.join(', ') }
  })
}
