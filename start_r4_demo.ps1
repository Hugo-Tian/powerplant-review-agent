param(
    [string]$FactoryDirectory = $env:LLAMAFACTORY_DIR,
    [string]$CliPath = $env:LLAMAFACTORY_CLI,
    [string]$ModelPath = '',
    [string]$AdapterPath = '',
    [string]$Port = '',
    [string]$PublicModel = '',
    [switch]$Priority14B
)

$ErrorActionPreference = 'Stop'

if (-not $FactoryDirectory) {
    $workspace = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
    $FactoryDirectory = Join-Path (Split-Path -Parent $workspace) '大模型后训练学习/LlamaFactory'
}
if (-not (Test-Path -LiteralPath $FactoryDirectory)) {
    throw "LLaMA Factory directory not found: $FactoryDirectory. Pass -FactoryDirectory or set `$env:LLAMAFACTORY_DIR."
}
$factory = (Resolve-Path -LiteralPath $FactoryDirectory).Path

if (-not $CliPath) {
    $CliPath = Join-Path $factory '../.venv/Scripts/llamafactory-cli.exe'
}

if ($Priority14B) {
    $model = if ($ModelPath) { $ModelPath } elseif ($env:PRIORITY14B_MODEL_PATH) { $env:PRIORITY14B_MODEL_PATH } else { 'Qwen/Qwen2.5-14B-Instruct' }
    $adapter = if ($AdapterPath) { $AdapterPath } elseif ($env:PRIORITY14B_ADAPTER_PATH) { $env:PRIORITY14B_ADAPTER_PATH } else { 'saves/Qwen2.5-14B-Instruct/lora/train_14b_priority_no_prefill_v4_three_grades' }
    $resolvedPort = if ($Port) { $Port } elseif ($env:PRIORITY14B_PORT) { $env:PRIORITY14B_PORT } else { '8015' }
    $resolvedPublicModel = if ($PublicModel) { $PublicModel } elseif ($env:PRIORITY14B_MODEL) { $env:PRIORITY14B_MODEL } else { 'powerplant-priority-14b' }
    $logPrefix = 'priority14b-v4-model'
    $tokens = '128'
    $env:PRIORITY14B_API_URL = "http://127.0.0.1:$resolvedPort/v1"
    $env:PRIORITY14B_MODEL = $resolvedPublicModel
    $env:R4_API_URL = $null
} else {
    $model = if ($ModelPath) { $ModelPath } elseif ($env:R4_MODEL_PATH) { $env:R4_MODEL_PATH } else { 'Qwen/Qwen2.5-7B-Instruct' }
    $adapter = if ($AdapterPath) { $AdapterPath } elseif ($env:R4_ADAPTER_PATH) { $env:R4_ADAPTER_PATH } else { 'saves/Qwen2.5-7B-Instruct/lora/train_v5_upward_failure_r4_lr1e5' }
    $resolvedPort = if ($Port) { $Port } elseif ($env:R4_PORT) { $env:R4_PORT } else { '8014' }
    $resolvedPublicModel = if ($PublicModel) { $PublicModel } elseif ($env:R4_MODEL) { $env:R4_MODEL } else { 'powerplant-r4' }
    $logPrefix = 'r4-model'
    $tokens = '512'
    $env:R4_API_URL = "http://127.0.0.1:$resolvedPort/v1"
    $env:R4_MODEL = $resolvedPublicModel
    $env:PRIORITY14B_API_URL = $null
}

$adapterFullPath = if ([System.IO.Path]::IsPathRooted($adapter)) { $adapter } else { Join-Path $factory $adapter }
if (-not (Test-Path -LiteralPath $CliPath)) {
    throw "LLaMA Factory CLI not found: $CliPath. Pass -CliPath or set `$env:LLAMAFACTORY_CLI."
}
if (-not (Test-Path -LiteralPath (Join-Path $adapterFullPath 'adapter_model.safetensors'))) {
    throw "Adapter checkpoint missing: $adapterFullPath/adapter_model.safetensors. Pass -AdapterPath or set env var."
}

$env:API_HOST = '127.0.0.1'
$env:API_PORT = $resolvedPort
$env:API_MODEL_NAME = $resolvedPublicModel
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'

function Get-LocalModels {
    try {
        Invoke-RestMethod "http://127.0.0.1:$resolvedPort/v1/models" -TimeoutSec 2
    } catch {
        $null
    }
}

$models = Get-LocalModels
if ($models -and $env:API_MODEL_NAME -notin $models.data.id) {
    throw "Port $resolvedPort is already in use by another model."
}
if (-not $models) {
    $logs = Join-Path $PSScriptRoot 'logs'
    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    $options = @(
        'api', '--model_name_or_path', $model, '--adapter_name_or_path', $adapterFullPath,
        '--template', 'qwen', '--finetuning_type', 'lora', '--quantization_method', 'bnb',
        '--quantization_bit', '4', '--double_quantization', 'True', '--flash_attn', 'auto',
        '--infer_backend', 'huggingface', '--max_new_tokens', $tokens, '--temperature', '0.01',
        '--top_p', '0.7', '--trust_remote_code', 'True'
    )
    $processOptions = @{
        FilePath = $CliPath
        ArgumentList = $options
        WorkingDirectory = $factory
        WindowStyle = 'Hidden'
        RedirectStandardOutput = (Join-Path $logs "$logPrefix.stdout.log")
        RedirectStandardError = (Join-Path $logs "$logPrefix.stderr.log")
        PassThru = $true
    }
    $server = Start-Process @processOptions
    Write-Host "Loading $resolvedPublicModel on the local GPU (port $resolvedPort)..."
    $deadline = (Get-Date).AddMinutes(3)
    do {
        if ($server.HasExited) { break }
        Start-Sleep -Seconds 2
        $models = Get-LocalModels
    } while (-not $models -and (Get-Date) -lt $deadline)
    if (-not $models) {
        throw "Failed to load $resolvedPublicModel. Check logs/$logPrefix.stderr.log."
    }
}

& (Join-Path $PSScriptRoot 'start_demo.bat')
