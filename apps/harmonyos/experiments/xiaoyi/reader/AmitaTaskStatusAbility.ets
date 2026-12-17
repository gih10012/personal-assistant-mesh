import { UIAbility } from '@kit.AbilityKit';

// Dedicated non-exported host. A background intent does not run EntryAbility
// startup, register work, start a window or take over the owner's foreground.
export default class AmitaTaskStatusAbility extends UIAbility {}
