import {build} from 'vite'
import {resolve} from 'node:path'
import react from '@vitejs/plugin-react'
await build({configFile:false,plugins:[react()],resolve:{alias:{
 '@/shared/api/tokenUsage':resolve('tests/usage-ui/mock.js'),
 '@/shared/api/oneClickCve':resolve('tests/usage-ui/mock.js'),
 '@':resolve('src')
}},build:{outDir:'tests/usage-ui/out',lib:{entry:resolve('tests/usage-ui/app.jsx'),formats:['iife'],name:'UsageTest',fileName:()=> 'test.js'}}})
