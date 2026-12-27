// Regenerate alongside data/pet-v1.json when workshop presets change.
// Node is only used at development time. The inference worker uses Python.
import { writeFileSync } from 'node:fs'
import * as dogs from '../../entropydrop_frontend/packages/voxel-pet/src/config.js'
import * as cats from '../../entropydrop_frontend/packages/voxel-pet/cat_editor/src/config.js'

function defaults(options, preset) {
    return Object.keys(options).map(id => '    ' + JSON.stringify(preset(id))).join(',\n')
}

const json = [
    '{',
    '  "dog": [', defaults(dogs.PRESETS, dogs.presetDog), '  ],',
    '  "cat": [', defaults(cats.PRESETS, cats.presetCat), '  ]',
    '}',
    '',
]
writeFileSync(new URL('./presets.json', import.meta.url), json.join('\n'))
