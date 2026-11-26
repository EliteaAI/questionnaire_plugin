// File types a SharePoint source may index. Keep both lists equal to SHAREPOINT_DOCUMENT_TYPES and
// SHAREPOINT_MORE_TYPES in core/sources/service.py: the backend refuses any other type.
export const DOCUMENT_TYPES = [
  '.pdf', '.docx', '.pptx', '.xlsx', '.xls', '.txt', '.md', '.mdx', '.csv', '.json', '.jsonl',
  '.htm', '.html', '.xml', '.yml', '.yaml', '.eml', '.msg',
]

export const MORE_TYPES = [
  '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg',
  '.py', '.js', '.ts', '.java', '.cpp', '.c', '.h', '.hpp', '.cs', '.rb', '.go', '.php', '.swift',
  '.kt', '.rs', '.m', '.scala', '.pl', '.sh', '.bat', '.lua', '.r', '.pas', '.asm', '.dart',
  '.groovy', '.sql', '.jsx', '.tsx', '.mjs', '.cjs', '.hs', '.bash', '.zsh', '.pm', '.toml',
  '.ini', '.cfg', '.conf', '.env',
]

// A new source starts with the two document types people ask for most.
export const DEFAULT_FILE_TYPES = ['.pdf', '.docx']

const ORDER = [...DOCUMENT_TYPES, ...MORE_TYPES]

// Keeps the list order of the page, so two lists with the same types are equal.
export const orderedTypes = types => ORDER.filter(type => types.includes(type))

export const sameTypes = (a, b) => orderedTypes(a).join(' ') === orderedTypes(b).join(' ')
